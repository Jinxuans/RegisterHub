"""
Email Client -- Disposable Multi-Backend with Failover, plus paid Remail.

Provides mailboxes for account registration workflows that require email
verification. Adapters obtain a client via `build_mail_client(config)`.

Design notes
------------
* Three independent public providers are supported. If one is down, rate
  limited, or returns an unexpected payload, the client transparently fails
  over to the next. A single dead provider must never break a registration run.
* Every failure is surfaced as an exception. The client NEVER fabricates a
  placeholder address on network failure -- writing a fake mailbox into a
  signup form produces a silent hang instead of an actionable error.
* No credentials required. These are public, no-signup services.
* Remail (https://remail.best, paid) is a separate opt-in client, never part
  of the free failover chain: every order spends wallet balance.
* SMSBower (https://smsbower.app, paid) is the same kind of opt-in client: one
  activation per mailbox, and it returns only a verification code (no body).

Provider capability matrix (verified live):

    provider          create  read    auth         sample domain
    ---------------   ------  -----   ----------   ------------------------
    mail.tm           201     200     Bearer       fldubai.com
    guerrillamail     200     200     sid_token    guerrillamailblock.com
    tempmail.io       200     200     Bearer       bwmyga.com
"""
import os
import re
import functools
import time
import secrets
import uuid
import string
from datetime import datetime
from typing import Optional, List, Dict, Any, Tuple, Callable, Union

import requests


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class MailboxError(RuntimeError):
    """Base class for temporary-mailbox failures."""


class NoProviderAvailable(MailboxError):
    """Every configured provider failed to issue a usable mailbox."""


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _random_local_part(length: int = 12) -> str:
    """Return a cryptographically random lowercase-alphanumeric local part for an address."""
    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _random_password(length: int = 16) -> str:
    """Return a cryptographically random password suitable for provider account creation."""
    alphabet = string.ascii_letters + string.digits + "!@#$%"
    return "".join(secrets.choice(alphabet) for _ in range(length))


# ---------------------------------------------------------------------------
# Backend: mail.tm
# ---------------------------------------------------------------------------

class _MailTmBackend:
    """mail.tm -- JSON REST, Bearer token auth."""

    name = "mail.tm"
    base = "https://api.mail.tm"

    def __init__(self, proxies: Optional[Dict[str, str]], timeout: int):
        self.proxies = proxies
        self.timeout = timeout
        self._token: Optional[str] = None
        self._address: Optional[str] = None

    def _headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"} if self._token else {}

    def create(self) -> str:
        r = requests.get(f"{self.base}/domains", proxies=self.proxies, timeout=self.timeout)
        r.raise_for_status()
        members = r.json().get("hydra:member") or []
        if not members:
            raise MailboxError("mail.tm returned no available domains")
        domain = members[0]["domain"]

        address = f"{_random_local_part()}@{domain}"
        password = _random_password()

        r = requests.post(
            f"{self.base}/accounts",
            json={"address": address, "password": password},
            proxies=self.proxies, timeout=self.timeout,
        )
        if r.status_code >= 300:
            raise MailboxError(f"mail.tm create failed: {r.status_code} {r.text[:120]}")

        r = requests.post(
            f"{self.base}/token",
            json={"address": address, "password": password},
            proxies=self.proxies, timeout=self.timeout,
        )
        if r.status_code >= 300:
            raise MailboxError(f"mail.tm token failed: {r.status_code} {r.text[:120]}")

        self._token = r.json()["token"]
        self._address = address
        return address

    def messages(self) -> List[Dict[str, Any]]:
        r = requests.get(
            f"{self.base}/messages",
            headers=self._headers(), proxies=self.proxies, timeout=self.timeout,
        )
        r.raise_for_status()
        out = []
        for m in r.json().get("hydra:member") or []:
            out.append({"id": m.get("id"), "subject": m.get("subject", "")})
        return out

    def body(self, message_id: Any) -> str:
        r = requests.get(
            f"{self.base}/messages/{message_id}",
            headers=self._headers(), proxies=self.proxies, timeout=self.timeout,
        )
        r.raise_for_status()
        j = r.json()
        # mail.tm returns `html` as a list of HTML strings; normalize before join.
        raw_html = j.get("html") or ""
        if isinstance(raw_html, list):
            raw_html = "\n".join(str(part) for part in raw_html if part)
        return "\n".join(filter(None, [str(j.get("subject") or ""), str(j.get("text") or ""), str(raw_html)]))


# ---------------------------------------------------------------------------
# Backend: tempmail.io
# ---------------------------------------------------------------------------

class _TempMailIoBackend:
    """tempmail.io -- JSON REST, Bearer token auth."""

    name = "tempmail.io"
    base = "https://api.internal.temp-mail.io/api/v3"

    def __init__(self, proxies: Optional[Dict[str, str]], timeout: int):
        self.proxies = proxies
        self.timeout = timeout
        self._token: Optional[str] = None
        self._address: Optional[str] = None

    def create(self) -> str:
        r = requests.get(f"{self.base}/domains", proxies=self.proxies, timeout=self.timeout)
        r.raise_for_status()
        payload = r.json()
        # Response shape has varied: a bare list, or {"domains": [{"name": ...}]}.
        if isinstance(payload, dict):
            domains = payload.get("domains") or []
            domain = domains[0]["name"] if domains else None
        elif isinstance(payload, list):
            first = payload[0] if payload else None
            domain = first["name"] if isinstance(first, dict) else first
        else:
            domain = None
        if not domain:
            raise MailboxError("tempmail.io returned no available domains")

        r = requests.post(
            f"{self.base}/email/new",
            json={"name": _random_local_part(), "domain": domain},
            proxies=self.proxies, timeout=self.timeout,
        )
        if r.status_code >= 300:
            raise MailboxError(f"tempmail.io create failed: {r.status_code} {r.text[:120]}")

        j = r.json()
        self._token = j.get("token")
        self._address = j.get("email")
        if not self._address:
            raise MailboxError("tempmail.io returned no address")
        return self._address

    def messages(self) -> List[Dict[str, Any]]:
        r = requests.get(
            f"{self.base}/email/{self._address}/messages",
            headers={"Authorization": f"Bearer {self._token}"},
            proxies=self.proxies, timeout=self.timeout,
        )
        r.raise_for_status()
        data = r.json()
        if isinstance(data, dict):
            data = data.get("messages") or []
        out = []
        for m in data or []:
            out.append({
                "id": m.get("id"),
                "subject": m.get("subject", ""),
                "body": m.get("body_text") or m.get("body_html") or "",
            })
        return out

    def body(self, message_id: Any) -> str:
        # tempmail.io returns bodies inline; no per-message fetch endpoint needed.
        for m in self.messages():
            if m.get("id") == message_id:
                return "\n".join(filter(None, [m.get("subject", ""), m.get("body", "")]))
        return ""


# ---------------------------------------------------------------------------
# Backend: Guerrilla Mail
# ---------------------------------------------------------------------------

class _GuerrillaMailBackend:
    """Guerrilla Mail -- query-string API, session-token auth (no signup)."""

    name = "guerrillamail"
    base = "https://api.guerrillamail.com/ajax.php"

    def __init__(self, proxies: Optional[Dict[str, str]], timeout: int):
        self.proxies = proxies
        self.timeout = timeout
        self._sid: Optional[str] = None
        self._address: Optional[str] = None

    def create(self) -> str:
        r = requests.get(
            f"{self.base}?f=get_email_address&ip=127.0.0.1&agent=autoregister",
            proxies=self.proxies, timeout=self.timeout,
        )
        r.raise_for_status()
        j = r.json()
        self._sid = j.get("sid_token")
        self._address = j.get("email_addr")
        if not (self._sid and self._address):
            raise MailboxError("guerrillamail returned no address/session")
        return self._address

    def messages(self) -> List[Dict[str, Any]]:
        # Guerrilla Mail serves a welcome message on first access. It occupies
        # the first slot, so reading only seq=0 would permanently miss the real
        # verification mail that arrives behind it. Walk forward until the
        # provider stops returning entries.
        out: List[Dict[str, Any]] = []
        seq = 0
        seen_ids = set()
        while seq < 25:  # hard ceiling; inboxes here hold a handful of messages
            r = requests.get(
                f"{self.base}?f=check_email&seq={seq}&sid_token={self._sid}",
                proxies=self.proxies, timeout=self.timeout,
            )
            r.raise_for_status()
            batch = r.json().get("list") or []
            if not batch:
                break
            advanced = False
            for m in batch:
                mid = m.get("mail_id")
                if mid in seen_ids:
                    continue
                seen_ids.add(mid)
                advanced = True
                out.append({
                    "id": mid,
                    "subject": m.get("mail_subject", ""),
                    "body": m.get("mail_excerpt", ""),
                })
            if not advanced:
                break
            seq += len(batch)
        return out

    def body(self, message_id: Any) -> str:
        r = requests.get(
            f"{self.base}?f=fetch_email&email_id={message_id}&sid_token={self._sid}",
            proxies=self.proxies, timeout=self.timeout,
        )
        r.raise_for_status()
        j = r.json()
        # Guerrilla returns raw RFC822 in mail_body; strip tags for matching.
        raw = "\n".join(filter(None, [j.get("mail_subject", ""), j.get("mail_body", "")]))
        return re.sub(r"<[^>]+>", " ", raw)


# ---------------------------------------------------------------------------
# Public client
# ---------------------------------------------------------------------------

_BACKENDS: Tuple[Callable[..., Any], ...] = (
    _MailTmBackend,
    _TempMailIoBackend,
    _GuerrillaMailBackend,
)


# 等信统一计时：站点适配器直接调这两个方法，必须在这里打点，否则拿不到 wait_mail 数据。
def _timed_mail_wait(fn):
    @functools.wraps(fn)
    def _wrapper(*args, **kwargs):
        from core.stages import stage_timer

        with stage_timer("wait_mail"):
            return fn(*args, **kwargs)

    return _wrapper


class DisposableMailClient:
    """
    Zero-config temporary mailbox with automatic provider failover.

    Usage:
        client = DisposableMailClient()
        email = client.create_mailbox()          # e.g. "a1b2c3d4e5f6@fldubai.com"
        ... submit signup form with `email` ...
        code = client.poll_for_verification_code(timeout_secs=120)

    Args:
        proxy:      Optional proxy URL applied to all provider requests, e.g.
                    "http://127.0.0.1:8080". When omitted, the standard
                    HTTP_PROXY / HTTPS_PROXY environment variables are honoured.
        timeout:    Per-request timeout in seconds.
        providers:  Optional explicit backend ordering by name; defaults to the
                    built-in order (mail.tm -> tempmail.io -> guerrillamail).
    """

    def __init__(self, proxy: Optional[str] = None, timeout: int = 20,
                 providers: Optional[List[str]] = None):
        self.timeout = timeout
        self.proxies = {"http": proxy, "https": proxy} if proxy else None
        self.active_address: Optional[str] = None
        self.provider: Optional[str] = None
        self._backend = None
        self._attempts: List[str] = []

        registry = {b.name: b for b in _BACKENDS}
        names = providers if providers else [b.name for b in _BACKENDS]
        self._order = [registry[n] for n in names if n in registry]
        if not self._order:
            self._order = list(_BACKENDS)

    # -- lifecycle ---------------------------------------------------------

    def create_mailbox(self) -> str:
        """
        Acquire a fresh temporary mailbox.

        Tries each backend in order and returns the first usable address.
        Raises NoProviderAvailable if every provider fails -- it never returns
        a fabricated address.
        """
        errors: List[str] = []
        self._attempts = []

        for backend_cls in self._order:
            name = backend_cls.name
            self._attempts.append(name)
            try:
                backend = backend_cls(self.proxies, self.timeout)
                address = backend.create()
                if not address or "@" not in address:
                    raise MailboxError(f"{name} returned a malformed address: {address!r}")

                self._backend = backend
                self.active_address = address
                self.provider = name
                return address
            except Exception as e:
                errors.append(f"{name}: {type(e).__name__}: {str(e)[:110]}")
                continue

        detail = "\n  ".join(errors)
        raise NoProviderAvailable(
            "All temporary-mail providers failed. Tried:\n  " + detail +
            "\n\nHints: check network/proxy connectivity, or run "
            "`python main.py doctor` to diagnose the environment.\n"
            "If the target site requires a trusted mailbox, supply your own "
            "address via the site adapter instead of a disposable one."
        )

    # -- reading -----------------------------------------------------------

    def check_messages(self) -> List[Dict[str, Any]]:
        """Return the current inbox as a list of {id, subject, body?} dicts."""
        if not self._backend:
            return []
        try:
            return self._backend.messages()
        except Exception:
            # A transient read error must not abort an in-flight poll loop;
            # the caller retries on the next tick.
            return []

    def read_message(self, message_id: Any) -> str:
        """Return the flattened text body of one message."""
        if not self._backend:
            return ""
        try:
            return self._backend.body(message_id)
        except Exception:
            return ""

    # -- polling -----------------------------------------------------------

    @_timed_mail_wait
    def poll_for_verification_code(
        self,
        timeout_secs: int = 120,
        pattern: str = r"\b\d{4,8}\b",
        first_interval: float = 3.0,
        max_interval: float = 10.0,
    ) -> Optional[str]:
        """
        Poll the inbox until a code matching `pattern` arrives.

        Uses adaptive backoff -- fast on the first ticks (verification mail
        usually lands within seconds), then easing off to reduce request load.

        Returns the matched code, or None on timeout.
        """
        if not self._backend:
            raise MailboxError("create_mailbox() must be called before polling")

        deadline = time.time() + timeout_secs
        interval = first_interval
        seen: set = set()

        while time.time() < deadline:
            for msg in self.check_messages():
                mid = msg.get("id")
                if mid in seen:
                    continue

                excerpt = msg.get("body") or ""
                match = re.search(pattern, excerpt)
                if match:
                    seen.add(mid)
                    return match.group(0)
                full_text = self.read_message(mid)
                if full_text:
                    # Only mark message as seen once its full body was actually fetched
                    seen.add(mid)
                    if full_text != excerpt:
                        match = re.search(pattern, full_text)
                        if match:
                            return match.group(0)

            time.sleep(interval)
            interval = min(interval * 1.3, max_interval)

        return None

    @_timed_mail_wait
    def poll_for_verification_link(
        self,
        timeout_secs: int = 120,
        url_pattern: str = r'https?://[^\s"\'<>]+',
        first_interval: float = 3.0,
        max_interval: float = 10.0,
    ) -> Optional[str]:
        """Poll the inbox until a URL matching `url_pattern` arrives."""
        if not self._backend:
            raise MailboxError("create_mailbox() must be called before polling")

        deadline = time.time() + timeout_secs
        interval = first_interval
        seen: set = set()

        while time.time() < deadline:
            for msg in self.check_messages():
                mid = msg.get("id")
                if mid in seen:
                    continue

                excerpt = msg.get("body") or ""
                match = re.search(url_pattern, excerpt)
                if match:
                    seen.add(mid)
                    return match.group(0).rstrip(".,;)\"'")
                full_text = self.read_message(mid)
                if full_text:
                    # Only mark message as seen once its full body was actually fetched
                    seen.add(mid)
                    if full_text != excerpt:
                        match = re.search(url_pattern, full_text)
                        if match:
                            return match.group(0).rstrip(".,;)\"'")

            time.sleep(interval)
            interval = min(interval * 1.3, max_interval)

        return None


# ---------------------------------------------------------------------------
# Paid provider: Remail (https://remail.best, OpenAPI at /openapi.json)
# ---------------------------------------------------------------------------

def _parse_ts(value: Optional[str]) -> Optional[float]:
    """Parse an RFC3339 timestamp (Z / offset, any fraction digits) to epoch seconds."""
    if not value:
        return None
    m = re.match(r"^(.*?T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?$", value)
    if not m:
        return None
    base, frac, tz = m.groups()
    try:
        dt = datetime.fromisoformat(base + ("+00:00" if tz in (None, "Z") else tz))
    except ValueError:
        return None
    return dt.timestamp() + (float("0." + frac) if frac else 0.0)


class RemailClient:
    """
    Remail order-based mailbox: one paid order per mailbox.

    Flow: POST /v1/open/orders (API Key) -> deliveryEmail + serviceToken;
    GET /v1/pickup?email=&token= (serviceToken only) -> messages with a
    server-extracted `verificationCode`.

    The serviceToken only receives mail matching the chosen project's rules,
    so `project_id` must be the Remail project for the target site.
    The serviceToken is a credential: it is kept in memory and never logged.

    Exposes the same public surface as DisposableMailClient.
    """

    base = "https://remail.best"
    _DEAD_STATUSES = {"failed", "refunded", "closed"}

    def __init__(self, api_key: str, project_id: int, email_suffix: str = "outlook",
                 service_mode: str = "code", supply: str = "private_first",
                 reuse_order: str = "",
                 proxy: Optional[str] = None, timeout: int = 20):
        if not api_key:
            raise MailboxError("Remail api_key is required (env REMAIL_API_KEY or mail.remail.api_key)")
        if not project_id:
            raise MailboxError("Remail project_id is required (mail.remail.project_id)")
        if service_mode not in ("code", "purchase"):
            raise MailboxError(f"Remail service_mode must be 'code' or 'purchase', got {service_mode!r}")
        self._api_key = api_key
        self.project_id = int(project_id)
        self.email_suffix = email_suffix
        self.service_mode = service_mode
        self.supply = supply
        # Reuse an already-paid order instead of buying a new mailbox: iCloud
        # purchase orders stay receivable for about an hour, and a resumed run
        # should not spend another $24 on a duplicate address.
        self.reuse_order = reuse_order
        self.timeout = timeout
        self.proxies = {"http": proxy, "https": proxy} if proxy else None

        self.provider = "remail"
        self.active_address: Optional[str] = None
        self.order_no: Optional[str] = None
        self.receive_until: Optional[float] = None
        self._token: Optional[str] = None
        self._next_fetch_at: float = 0.0

    # -- lifecycle ---------------------------------------------------------

    def adopt_order(self, order_no: str) -> str:
        """Bind an existing active order instead of placing a new one."""
        r = requests.get(
            f"{self.base}/v1/open/orders/{order_no}",
            headers={"Authorization": f"Bearer {self._api_key}"},
            proxies=self.proxies, timeout=self.timeout,
        )
        try:
            j = r.json()
        except ValueError:
            j = {}
        if r.status_code >= 300:
            raise MailboxError(f"remail order lookup failed: {r.status_code} {j.get('message') or r.text[:160]}")

        status = j.get("status")
        if status in self._DEAD_STATUSES:
            raise MailboxError(f"remail order {order_no} is {status}; cannot reuse")
        address, token = j.get("deliveryEmail"), j.get("serviceToken")
        if not address or not token:
            raise MailboxError(f"remail order {order_no} exposes no address/serviceToken")

        self.order_no = j.get("orderNo") or order_no
        self.receive_until = _parse_ts(j.get("receiveUntil"))
        self.active_address = address
        self._token = token
        return address

    def create_mailbox(self) -> str:
        """Place one order (or adopt `reuse_order`) and return its delivery address."""
        if self.reuse_order:
            address = self.adopt_order(self.reuse_order)
            self.reuse_order = ""
            return address

        r = requests.post(
            f"{self.base}/v1/open/orders",
            params={"serviceMode": self.service_mode, "supply": self.supply},
            json={"projectId": self.project_id, "emailSuffix": self.email_suffix},
            headers={"Authorization": f"Bearer {self._api_key}", "Idempotency-Key": uuid.uuid4().hex},
            proxies=self.proxies, timeout=self.timeout,
        )
        try:
            j = r.json()
        except ValueError:
            j = {}
        if r.status_code >= 300:
            raise MailboxError(
                f"remail order failed: {r.status_code} {j.get('code') or ''} {j.get('message') or r.text[:160]}".strip()
            )

        status = j.get("status")
        if status in self._DEAD_STATUSES:
            raise MailboxError(f"remail order {j.get('orderNo')} {status}: {j.get('failureCode') or 'unknown'}")
        address, token = j.get("deliveryEmail"), j.get("serviceToken")
        if not address or "@" not in address or not token:
            raise MailboxError(f"remail order {j.get('orderNo')} returned no address/serviceToken (status={status})")

        self.order_no = j.get("orderNo")
        self.receive_until = _parse_ts(j.get("receiveUntil"))
        self.active_address = address
        self._token = token
        return address

    # -- reading -----------------------------------------------------------

    def _pickup_params(self) -> Dict[str, str]:
        return {"email": self.active_address or "", "token": self._token or ""}

    def check_messages(self) -> List[Dict[str, Any]]:
        """Return the current inbox as {id, subject, body, code} dicts; [] on transient errors."""
        if not self._token:
            return []
        try:
            r = requests.get(f"{self.base}/v1/pickup", params=self._pickup_params(),
                             proxies=self.proxies, timeout=self.timeout)
        except requests.RequestException:
            return []
        if r.status_code == 429:
            retry = r.headers.get("Retry-After", "")
            self._next_fetch_at = time.time() + (int(retry) if retry.isdigit() else 10)
            return []
        if r.status_code >= 300:
            return []
        try:
            j = r.json()
        except ValueError:
            return []
        nxt = _parse_ts((j.get("fetch") or {}).get("nextFetchAllowedAt"))
        if nxt:
            self._next_fetch_at = nxt
        out = []
        for m in j.get("items") or []:
            mid = m.get("id")
            out.append({
                # Aggregated results carry no id; key them by content instead.
                "id": mid if mid else f"{m.get('receivedAt')}|{m.get('sender')}|{m.get('subject')}",
                "fetchable": bool(mid),
                "subject": m.get("subject", ""),
                "body": "\n".join(filter(None, [m.get("subject", ""), m.get("bodyPreview", "")])),
                "code": m.get("verificationCode") or "",
                "received_at": _parse_ts(m.get("receivedAt")) or 0.0,
            })
        return out

    def read_message(self, message_id: Any) -> str:
        """Return subject + full body of one message; "" when unavailable."""
        if not self._token or not isinstance(message_id, int):
            return ""
        try:
            r = requests.get(f"{self.base}/v1/pickup/messages/{message_id}", params=self._pickup_params(),
                             proxies=self.proxies, timeout=self.timeout)
            r.raise_for_status()
            j = r.json()
        except (requests.RequestException, ValueError):
            return ""
        return "\n".join(filter(None, [j.get("subject", ""), j.get("body") or j.get("bodyPreview", "")]))

    # -- polling -----------------------------------------------------------

    def _poll(self, extract: Callable[[Dict[str, Any]], Optional[str]], timeout_secs: int,
              first_interval: float, max_interval: float,
              since: Optional[float] = None) -> Optional[str]:
        if not self._token:
            raise MailboxError("create_mailbox() must be called before polling")
        deadline = time.time() + timeout_secs
        if self.receive_until:
            deadline = min(deadline, self.receive_until)
        interval = first_interval
        seen: set = set()
        while time.time() < deadline:
            for msg in self.check_messages():
                if msg["id"] in seen:
                    continue
                seen.add(msg["id"])
                # A reused mailbox still shows the previous code; ignoring mail
                # older than the current request is what makes login polling safe.
                # 0.0 means the backend gave no timestamp, which must not be
                # mistaken for "ancient" (that would drop the real code) nor for
                # "fresh" (that would return a stale code) -- treat it as unknown
                # and only reject messages with a confirmed older timestamp.
                received_at = msg.get("received_at")
                if since is not None and received_at and received_at < since:
                    continue
                hit = extract(msg)
                if hit:
                    return hit
            wait = max(interval, self._next_fetch_at - time.time())
            time.sleep(max(0.0, min(wait, deadline - time.time())))
            interval = min(interval * 1.3, max_interval)
        return None

    def _full_text(self, msg: Dict[str, Any]) -> str:
        if msg.get("fetchable"):
            return self.read_message(msg["id"]) or msg.get("body", "")
        return msg.get("body", "")

    def poll_for_verification_code(self, timeout_secs: int = 120, pattern: str = r"\b\d{4,8}\b",
                                   first_interval: float = 3.0, max_interval: float = 10.0,
                                   since: Optional[float] = None) -> Optional[str]:
        """Poll until a code matching `pattern` arrives; the server-extracted code wins when it matches."""
        def extract(msg):
            code = msg.get("code", "")
            if code and re.fullmatch(pattern, code):
                return code
            for text in (msg.get("body", ""), self._full_text(msg)):
                match = re.search(pattern, text or "")
                if match:
                    return match.group(0)
            return None
        return self._poll(extract, timeout_secs, first_interval, max_interval, since=since)

    def poll_for_verification_link(self, timeout_secs: int = 120, url_pattern: str = r'https?://[^\s"\'<>]+',
                                   first_interval: float = 3.0, max_interval: float = 10.0) -> Optional[str]:
        """Poll until a URL matching `url_pattern` arrives (reads the full body; previews truncate links)."""
        def extract(msg):
            match = re.search(url_pattern, self._full_text(msg) or "")
            return match.group(0).rstrip(".,;)\"'") if match else None
        return self._poll(extract, timeout_secs, first_interval, max_interval)


class SmsbowerMailClient:
    """
    SMSBower temporary-mail order (https://smsbower.app, paid).

    Flow: GET /api/mail/getActivation -> mail + mailId; GET /api/mail/getCode
    -> the verification code for that activation; GET /api/mail/setStatus
    -> close (3, charged) or cancel (2, refunded).

    The API hands back a code, never a message body, so link extraction is
    unsupported here. `service` is an SMSBower service code (see
    `handler_api.php?action=getMailServicesList`), `domain` is one of the
    domains published in the mails API docs.

    Exposes the same public surface as DisposableMailClient for adapters.
    """

    base = "https://smsbower.page/api/mail"

    def __init__(self, api_key: str, service: str, domain: str = "", max_price: Any = None,
                 alias: int = 0, proxy: Optional[str] = None, timeout: int = 20):
        if not api_key:
            raise MailboxError("SMSBower api_key is required (env SMSBOWER_API_KEY or mail.smsbower.api_key)")
        if not service:
            raise MailboxError(
                "SMSBower service code is required (mail.smsbower.service); fetch the list from "
                "handler_api.php?action=getMailServicesList"
            )
        self._api_key = api_key
        self.service = service
        self.domain = domain
        self.max_price = max_price
        self.alias = int(alias or 0)
        self.timeout = timeout
        self.proxies = {"http": proxy, "https": proxy} if proxy else None

        self.provider = "smsbower"
        self.active_address: Optional[str] = None
        self.mail_id: Any = None
        self._code_delivered = False

    # -- transport ---------------------------------------------------------

    def _call(self, endpoint: str, **params: Any) -> Dict[str, Any]:
        params["api_key"] = self._api_key
        try:
            r = requests.get(f"{self.base}/{endpoint}", params=params,
                             proxies=self.proxies, timeout=self.timeout)
        except requests.RequestException as exc:
            raise MailboxError(f"smsbower {endpoint} request failed: {exc}") from exc
        try:
            payload = r.json()
        except ValueError:
            raise MailboxError(f"smsbower {endpoint} returned non-JSON ({r.status_code}): {r.text[:160]}")
        if not isinstance(payload, dict):
            raise MailboxError(f"smsbower {endpoint} returned unexpected payload: {str(payload)[:160]}")
        return payload

    # -- lifecycle ---------------------------------------------------------

    def create_mailbox(self) -> str:
        """Buy one mailbox activation and return its address. Raises on any failure."""
        params: Dict[str, Any] = {"service": self.service}
        if self.domain:
            params["domain"] = self.domain
        if self.max_price not in (None, ""):
            params["maxPrice"] = self.max_price
        if self.alias:
            params["alias"] = self.alias

        j = self._call("getActivation", **params)
        if int(j.get("status") or 0) != 1:
            target = f"{self.service}/{self.domain or 'any domain'}"
            raise MailboxError(f"smsbower order failed ({target}): {j.get('error') or str(j)[:160]}")

        address = str(j.get("mail") or "").strip()
        mail_id = j.get("mailId")
        if "@" not in address or mail_id in (None, ""):
            raise MailboxError(f"smsbower order returned no address/mailId: {str(j)[:160]}")

        self.active_address = address
        self.mail_id = mail_id
        self._code_delivered = False
        return address

    def release(self) -> None:
        """Close the activation: charge (3) when a code was delivered, else cancel (2)."""
        if self.mail_id in (None, ""):
            return
        status = 3 if self._code_delivered else 2
        try:
            self._call("setStatus", id=self.mail_id, status=status)
        except Exception:
            pass
        finally:
            self.mail_id = None

    # -- polling -----------------------------------------------------------

    def poll_for_verification_code(self, timeout_secs: int = 120, pattern: str = r"\b\d{4,8}\b",
                                   first_interval: float = 3.0, max_interval: float = 10.0,
                                   since: Optional[float] = None) -> Optional[str]:
        """Poll getCode until a code matching `pattern` arrives; None on timeout.

        `since` is accepted for interface parity: an activation only ever
        returns codes for the mailbox it created, so there is nothing stale.
        """
        if self.mail_id in (None, ""):
            raise MailboxError("create_mailbox() must be called before polling")

        deadline = time.time() + timeout_secs
        interval = first_interval
        while time.time() < deadline:
            j = self._call("getCode", mailId=self.mail_id)
            if int(j.get("status") or 0) == 1:
                code = str(j.get("code") or "").strip()
                if code and re.fullmatch(pattern, code):
                    self._code_delivered = True
                    return code
            else:
                error = str(j.get("error") or "").strip()
                low = error.lower()
                if "canceled" in low or "cancelled" in low:
                    raise MailboxError(f"smsbower activation {self.mail_id} is canceled: {error}")
                if "pass mail id" in low:
                    raise MailboxError(f"smsbower rejected mailId {self.mail_id!r}: {error}")
            time.sleep(max(0.0, min(interval, deadline - time.time())))
            interval = min(interval * 1.3, max_interval)
        return None

    def poll_for_verification_link(self, timeout_secs: int = 120, url_pattern: str = r'https?://[^\s"\'<>]+',
                                   first_interval: float = 3.0, max_interval: float = 10.0) -> Optional[str]:
        raise MailboxError("SMSBower 只返回验证码，不返回邮件正文，无法提取激活链接；请改用 remail 或 imap")


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------

MailClient = Union[DisposableMailClient, RemailClient, SmsbowerMailClient]


def build_mail_client(config: Optional[Dict[str, Any]] = None) -> MailClient:
    """
    Build the mailbox client selected by `config["mail"]["provider"]`.

    "disposable" / "tempmail" (default) -> DisposableMailClient (free, failover chain).
    "remail"               -> RemailClient; api_key from env REMAIL_API_KEY,
                              else mail.remail.api_key.
    "smsbower"             -> SmsbowerMailClient; api_key from env SMSBOWER_API_KEY,
                              else mail.smsbower.api_key.
    """
    mail_cfg = (config or {}).get("mail") or {}
    provider = (mail_cfg.get("provider") or "disposable").lower()
    if provider in ("disposable", "tempmail"):
        return DisposableMailClient()
    if provider == "remail":
        rc = mail_cfg.get("remail") or {}
        return RemailClient(
            api_key=os.environ.get("REMAIL_API_KEY") or rc.get("api_key") or "",
            project_id=rc.get("project_id"),
            email_suffix=rc.get("email_suffix") or "outlook",
            service_mode=rc.get("service_mode") or "code",
            supply=rc.get("supply") or "private_first",
            reuse_order=os.environ.get("REMAIL_REUSE_ORDER") or rc.get("reuse_order") or "",
            proxy=rc.get("proxy"),
        )
    if provider == "smsbower":
        sc = mail_cfg.get("smsbower") or {}
        return SmsbowerMailClient(
            api_key=os.environ.get("SMSBOWER_API_KEY") or sc.get("api_key") or "",
            service=sc.get("service") or "",
            domain=sc.get("domain") or "",
            max_price=sc.get("max_price"),
            alias=sc.get("alias") or 0,
            proxy=sc.get("proxy"),
        )
    raise MailboxError(
        f"Unknown mail.provider {provider!r}; expected 'disposable', 'tempmail', 'remail' or 'smsbower' "
        "('builtin' and 'imap' are wired by the adapter's prepare_identity)"
    )
