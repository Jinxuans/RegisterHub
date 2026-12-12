"""
Local SOCKS5 Relay for Authenticated Upstream Proxies.

Chromium (and therefore Playwright) cannot use a SOCKS5 proxy that requires
username/password authentication -- it aborts with
``Browser does not support socks5 proxy authentication``. Residential proxy
gateways almost always require SOCKS5 auth, so this module exposes a local,
no-auth SOCKS5 listener that forwards every CONNECT through the authenticated
upstream gateway.

Design:
  * one OS thread per accepted connection (signup traffic is low volume);
  * hostnames are forwarded to the upstream unresolved (ATYP=0x03), so the
    exit node performs DNS and the client never leaks local resolver results;
  * both directions are pumped independently and half-closed correctly, which
    keeps HTTP keep-alive and TLS shutdown working;
  * credentials are never logged.

Usage:
  >>> relay = start_relay_from_url("socks5://user:pass@gateway:10000")
  >>> relay.url       # "socks5://127.0.0.1:54321" -> pass to Chromium
  >>> relay.stop()

CLI:
  python -m core.proxy_relay --upstream socks5://user:pass@host:10000 --listen 127.0.0.1:10801
"""
import argparse
import ipaddress
import logging
import socket
import struct
import threading
from typing import Optional, Set, Tuple
from urllib.parse import quote, unquote, urlsplit

log = logging.getLogger("proxy_relay")

_SOCKS_VERSION = 0x05
_CMD_CONNECT = 0x01
_ATYP_IPV4 = 0x01
_ATYP_DOMAIN = 0x03
_ATYP_IPV6 = 0x04

_REP_SUCCESS = 0x00
_REP_GENERAL_FAILURE = 0x01
_REP_HOST_UNREACHABLE = 0x04
_REP_COMMAND_NOT_SUPPORTED = 0x07


class Socks5Relay:
    """No-auth local SOCKS5 listener backed by an authenticated upstream SOCKS5."""

    def __init__(
        self,
        upstream_host: str,
        upstream_port: int,
        username: str = "",
        password: str = "",
        listen_host: str = "127.0.0.1",
        listen_port: int = 0,
        connect_timeout: float = 20.0,
    ):
        self.upstream_host = upstream_host
        self.upstream_port = int(upstream_port)
        self.username = username or ""
        self.password = password or ""
        self.listen_host = listen_host
        self.listen_port = int(listen_port)
        self.connect_timeout = connect_timeout

        self.port: int = 0
        self._server: Optional[socket.socket] = None
        self._accept_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._clients: Set[socket.socket] = set()
        self._lock = threading.Lock()

    # -- lifecycle ------------------------------------------------------

    @property
    def url(self) -> str:
        return f"socks5://{self.listen_host}:{self.port}"

    def start(self) -> "Socks5Relay":
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server.bind((self.listen_host, self.listen_port))
        self._server.listen(128)
        self._server.settimeout(0.5)
        self.port = self._server.getsockname()[1]
        self._accept_thread = threading.Thread(
            target=self._accept_loop, name="socks5-relay-accept", daemon=True
        )
        self._accept_thread.start()
        log.info("SOCKS5 relay %s -> %s:%s", self.url, self.upstream_host, self.upstream_port)
        return self

    def stop(self) -> None:
        self._stop_event.set()
        if self._server is not None:
            try:
                self._server.close()
            except OSError:
                pass
            self._server = None
        with self._lock:
            clients = list(self._clients)
            self._clients.clear()
        for sock in clients:
            _close(sock)
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=2)
            self._accept_thread = None

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.stop()

    # -- accept loop ----------------------------------------------------

    def _accept_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                client, _ = self._server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(
                target=self._handle_client, args=(client,), name="socks5-relay-client", daemon=True
            ).start()

    # -- per-connection handling ----------------------------------------

    def _handle_client(self, client: socket.socket) -> None:
        upstream: Optional[socket.socket] = None
        with self._lock:
            self._clients.add(client)
        try:
            client.settimeout(30)
            # Greeting: version + method count + methods.
            header = _recv_exact(client, 2)
            if header[0] != _SOCKS_VERSION:
                return
            methods = _recv_exact(client, header[1])
            if 0x00 not in methods:
                client.sendall(b"\x05\xff")
                return
            client.sendall(b"\x05\x00")

            # Request: version, command, reserved, address type.
            request = _recv_exact(client, 4)
            if request[0] != _SOCKS_VERSION or request[1] != _CMD_CONNECT:
                client.sendall(_reply(_REP_COMMAND_NOT_SUPPORTED))
                return
            host, port = _read_target(client, request[3])

            upstream = self._connect_upstream(host, port)
            if upstream is None:
                client.sendall(_reply(_REP_HOST_UNREACHABLE))
                return

            client.sendall(_reply(_REP_SUCCESS))
            client.settimeout(None)
            upstream.settimeout(None)
            self._pipe(client, upstream)
        except (OSError, ValueError, struct.error):
            pass
        finally:
            with self._lock:
                self._clients.discard(client)
            _close(client)
            if upstream is not None:
                _close(upstream)

    def _connect_upstream(self, host: str, port: int) -> Optional[socket.socket]:
        try:
            sock = socket.create_connection(
                (self.upstream_host, self.upstream_port), timeout=self.connect_timeout
            )
        except OSError as exc:
            log.warning("upstream connect failed: %s", exc)
            return None

        try:
            sock.settimeout(self.connect_timeout)
            # Offer username/password auth when credentials exist, no-auth otherwise.
            methods = b"\x02" if self.username else b"\x00"
            sock.sendall(bytes([_SOCKS_VERSION, 1]) + methods)
            chosen = _recv_exact(sock, 2)
            if chosen[0] != _SOCKS_VERSION:
                raise ValueError("bad SOCKS version")
            if chosen[1] == 0x02:
                user = self.username.encode("utf-8")
                pwd = self.password.encode("utf-8")
                sock.sendall(bytes([0x01, len(user)]) + user + bytes([len(pwd)]) + pwd)
                auth = _recv_exact(sock, 2)
                if auth[1] != 0x00:
                    raise ValueError("upstream auth rejected")
            elif chosen[1] != 0x00:
                raise ValueError(f"upstream requires unsupported auth method {chosen[1]}")

            sock.sendall(
                bytes([_SOCKS_VERSION, _CMD_CONNECT, 0x00]) + _encode_target(host, port)
            )
            reply = _recv_exact(sock, 4)
            if reply[1] != _REP_SUCCESS:
                raise ValueError(f"upstream CONNECT rejected ({reply[1]})")
            _discard_reply_address(sock, reply[3])
            sock.settimeout(None)
            return sock
        except (OSError, ValueError, struct.error) as exc:
            log.warning("upstream handshake failed for %s:%s: %s", host, port, exc)
            _close(sock)
            return None

    @staticmethod
    def _pipe(client: socket.socket, upstream: socket.socket) -> None:
        def pump(src: socket.socket, dst: socket.socket) -> None:
            try:
                while True:
                    data = src.recv(65536)
                    if not data:
                        break
                    dst.sendall(data)
            except OSError:
                pass
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        t1 = threading.Thread(target=pump, args=(client, upstream), daemon=True)
        t2 = threading.Thread(target=pump, args=(upstream, client), daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def normalize_proxy(value: str) -> str:
    """
    Accept the shapes proxy vendors actually paste and return a canonical URL.

    Vendors ship at least four spellings; only the URL form is valid for
    Playwright/urllib, so normalize rather than reject:

        host:port:user:pass            -> socks5://user:pass@host:port
        socks5://host:port:user:pass   -> socks5://user:pass@host:port
        user:pass@host:port            -> socks5://user:pass@host:port
        host:port                      -> socks5://host:port

    The scheme is inferred as socks5 when absent, because residential gateways
    are SOCKS5 in practice and an authenticated HTTP proxy has no such ambiguity.
    """
    raw = (value or "").strip()
    if not raw:
        return ""

    scheme = "socks5"
    body = raw
    if "://" in raw:
        scheme, _, body = raw.partition("://")
        scheme = scheme.lower()

    if "@" in body:
        # Already user:pass@host:port; only re-attach the scheme.
        return f"{scheme}://{body}"

    parts = body.split(":")
    if len(parts) >= 4:
        host, port, user = parts[0], parts[1], parts[2]
        password = ":".join(parts[3:])
        return f"{scheme}://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{port}"
    if len(parts) == 2:
        return f"{scheme}://{body}"
    return f"{scheme}://{body}"


def start_relay_from_url(
    proxy_url: str, listen_host: str = "127.0.0.1", listen_port: int = 0
) -> Socks5Relay:
    """Start a relay for a SOCKS5 proxy, accepting any vendor spelling."""
    parts = urlsplit(normalize_proxy(proxy_url))
    if parts.scheme.lower() not in ("socks5", "socks5h"):
        raise ValueError(f"expected a socks5:// URL, got {parts.scheme!r}")
    if not parts.hostname:
        raise ValueError("proxy URL is missing a host")
    relay = Socks5Relay(
        upstream_host=parts.hostname,
        upstream_port=parts.port or 1080,
        username=unquote(parts.username or ""),
        password=unquote(parts.password or ""),
        listen_host=listen_host,
        listen_port=listen_port,
    )
    return relay.start()


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError("connection closed during handshake")
        data += chunk
    return data


def _read_target(sock: socket.socket, atyp: int) -> Tuple[str, int]:
    if atyp == _ATYP_IPV4:
        raw = _recv_exact(sock, 4)
        host = str(ipaddress.IPv4Address(raw))
    elif atyp == _ATYP_IPV6:
        raw = _recv_exact(sock, 16)
        host = str(ipaddress.IPv6Address(raw))
    elif atyp == _ATYP_DOMAIN:
        length = _recv_exact(sock, 1)[0]
        host = _recv_exact(sock, length).decode("ascii", errors="ignore")
    else:
        raise ValueError(f"unsupported address type {atyp}")
    port = struct.unpack("!H", _recv_exact(sock, 2))[0]
    return host, port


def _encode_target(host: str, port: int) -> bytes:
    try:
        ip = ipaddress.ip_address(host)
        if isinstance(ip, ipaddress.IPv4Address):
            return bytes([_ATYP_IPV4]) + ip.packed + struct.pack("!H", port)
        return bytes([_ATYP_IPV6]) + ip.packed + struct.pack("!H", port)
    except ValueError:
        try:
            raw = host.encode("ascii")
        except UnicodeEncodeError:
            raw = host.encode("idna")
        return bytes([_ATYP_DOMAIN, len(raw)]) + raw + struct.pack("!H", port)


def _discard_reply_address(sock: socket.socket, atyp: int) -> None:
    if atyp == _ATYP_IPV4:
        _recv_exact(sock, 4)
    elif atyp == _ATYP_IPV6:
        _recv_exact(sock, 16)
    elif atyp == _ATYP_DOMAIN:
        length = _recv_exact(sock, 1)[0]
        _recv_exact(sock, length)
    _recv_exact(sock, 2)


def _reply(code: int) -> bytes:
    return bytes([_SOCKS_VERSION, code, 0x00, _ATYP_IPV4, 0, 0, 0, 0, 0, 0])


def _close(sock: socket.socket) -> None:
    try:
        sock.close()
    except OSError:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Local SOCKS5 relay with upstream auth")
    parser.add_argument("--upstream", required=True, help="socks5://user:pass@host:port")
    parser.add_argument("--listen", default="127.0.0.1:10801", help="listen host:port")
    args = parser.parse_args()

    host, _, port = args.listen.rpartition(":")
    relay = start_relay_from_url(
        args.upstream, listen_host=host or "127.0.0.1", listen_port=int(port)
    )
    print(f"[relay] listening on {relay.url} -> {relay.upstream_host}:{relay.upstream_port}")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        relay.stop()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
