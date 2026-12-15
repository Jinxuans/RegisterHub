"""
Standard Single-Thread Runner.
Manages browser lifecycle, logging, failure snapshot capture, and account ledger exports.
"""
import json
import os
import sys
import time
from pathlib import Path
from datetime import datetime
from typing import Dict, Any, Type, Optional, Tuple
from urllib.parse import unquote, urlsplit
from playwright.sync_api import sync_playwright, Page
from core.locks import atomic_write_text_safe, interprocess_file_lock

_ORIG_PLAYWRIGHT_SYNC = sync_playwright

try:
    from patchright.sync_api import sync_playwright as _patchright_sync_playwright
    HAS_PATCHRIGHT = True
except ImportError:
    _patchright_sync_playwright = None
    HAS_PATCHRIGHT = False


def resolve_browser_engine(stealth_backend: str = "auto", use_chrome_channel: bool = True, cdp_endpoint: Optional[str] = None):
    """Resolve sync_playwright factory, preferring Patchright (zero Runtime.enable) when installed."""
    # Respect unit-test monkeypatches on core.runner.sync_playwright
    if sync_playwright is not _ORIG_PLAYWRIGHT_SYNC:
        return "playwright", sync_playwright
    eff = (os.environ.get("REGISTERHUB_BROWSER_BACKEND") or stealth_backend or "auto").strip().lower()
    if eff == "playwright" or cdp_endpoint:
        return "playwright", sync_playwright
    if eff in ("auto", "patchright") and HAS_PATCHRIGHT and _patchright_sync_playwright is not None:
        if eff == "patchright" or use_chrome_channel:
            return "patchright", _patchright_sync_playwright
    return "playwright", sync_playwright

from core.adapter import BaseSiteAdapter
from core.stealth import apply_stealth_to_context, connect_fingerprint_browser


# ANSI Color formatting
C_GREEN = "\033[92m"
C_YELLOW = "\033[93m"
C_RED = "\033[91m"
C_CYAN = "\033[96m"
C_RESET = "\033[0m"


def _resolve_adapter_site_name(adapter_cls: Type[BaseSiteAdapter]) -> str:
    """Resolve canonical site adapter slug for ledger attribution."""
    explicit = str(getattr(adapter_cls, "site_name", "") or "").strip().lower()
    if explicit:
        return explicit.replace("-", "_")
    mod = str(getattr(adapter_cls, "__module__", "") or "").strip()
    if mod:
        stem = mod.rsplit(".", 1)[-1].strip().lower()
        if stem and stem not in ("__main__", "adapter", "runner"):
            return stem.replace("-", "_")
    return str(getattr(adapter_cls, "__name__", "") or "unknown").strip().lower()


def _select_runtime_entries(entries: list[dict], *, residential_only: bool = False) -> list[dict]:
    """住宅硬过滤：开启后只留住宅条目；一个都没有就报错，绝不静默改用机房 IP。

    prefer/sort 只能改变顺序，救不了「机房 IP 在目标站 100% 403」这种站；
    实测某站住宅出口可用率远高于机房，必须硬过滤。
    """
    items = list(entries or [])
    if not residential_only:
        return items
    res_only = [e for e in items if e.get("residential") or e.get("kind") == "residential_gateway"]
    if not res_only:
        raise RuntimeError("residential_only=true 但内置代理池没有住宅条目；拒绝改用机房 IP")
    return res_only


class StandardRunner:
    """Manages automation execution, failure snapshots, and ledger recording."""

    def __init__(self, config: Dict[str, Any], cdp_endpoint: Optional[str] = None):
        self.config = config
        browser_cfg = config.get("browser", {}) or {}
        env_headless = os.environ.get("RH_OVERRIDE_HEADLESS", "").strip().lower()
        if env_headless in ("1", "true", "yes"):
            self.headless = True
        elif env_headless in ("0", "false", "no"):
            self.headless = False
        else:
            self.headless = browser_cfg.get("headless", False)
        env_email = os.environ.get("RH_OVERRIDE_EMAIL", "").strip()
        if env_email:
            self.config = dict(self.config)
            self.config["email"] = env_email
        self.slow_mo = max(0, int(browser_cfg.get("slow_mo", 0) or 0))
        self.timeout_ms = max(5000, int(browser_cfg.get("timeout", 30000) or 30000))
        self.enable_stealth = browser_cfg.get("enable_stealth", True)
        self.use_chrome_channel = browser_cfg.get("use_chrome_channel", True)
        self.stealth_backend = str(browser_cfg.get("stealth_backend", "auto") or "auto")
        self.proxy_mode = str(
            browser_cfg.get("proxy_mode") or ("proxy" if browser_cfg.get("proxy") else "direct")
        ).strip().lower()
        self.proxy_server = browser_cfg.get("proxy") or os.environ.get("HTTP_PROXY") or os.environ.get("HTTPS_PROXY")
        self._proxy_relay = None
        self.cdp_endpoint = cdp_endpoint or browser_cfg.get("cdp_endpoint")
        # Leave the browser window open after the run until the operator
        # presses Enter, so the final page state can be inspected by hand.
        # Only meaningful with a visible window.
        self.keep_open = bool(browser_cfg.get("keep_open", False)) and not self.headless
        # "chrome" (Playwright/Chromium) or "camoufox" (Firefox with native
        # fingerprint masking). Camoufox is the stronger choice when a site runs
        # Trust & Safety fingerprint checks; Chrome is faster and better supported.
        self.engine = (browser_cfg.get("engine") or "chrome").lower()
        self.timezone = browser_cfg.get("timezone") or None
        self.locale = browser_cfg.get("locale") or "en-US"
        self.window = self._resolve_window(browser_cfg)
        # An explicit window_width/window_height beats the calibrated layout.
        self._window_explicit = "window_width" in browser_cfg or "window_height" in browser_cfg
        self.output_dir = Path(config.get("output_dir", "./results"))
        self.snapshot_dir = self.output_dir / "snapshots"
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        self.success_file = self.output_dir / "accounts.txt"
        self.meta_file = self.output_dir / "accounts_meta.json"
        self.failed_file = self.output_dir / "failed.txt"

    def log(self, level: str, msg: str):
        timestamp = datetime.now().strftime("%H:%M:%S")
        lvl = level.lower()
        if lvl == "success":
            tag = f"{C_GREEN}[SUCCESS]{C_RESET}"
        elif lvl == "warn":
            tag = f"{C_YELLOW}[WARN]{C_RESET}"
        elif lvl == "error":
            tag = f"{C_RED}[ERROR]{C_RESET}"
        else:
            tag = f"{C_CYAN}[INFO]{C_RESET}"
        print(f"[{timestamp}] {tag} {msg}")

    def capture_snapshot(self, page: Page, name_prefix: str = "failure") -> Optional[Path]:
        """Capture high-resolution screenshot for blackbox post-mortem review."""
        try:
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            shot_path = self.snapshot_dir / f"{name_prefix}_{ts}.png"
            page.screenshot(path=str(shot_path), full_page=False)
            self.log("info", f"Visual snapshot preserved: {shot_path.resolve()}")
            return shot_path
        except Exception as e:
            self.log("warn", f"Could not capture snapshot: {e}")
            return None

    def _record_account_meta(self, email: str, api_key: str, site_name: str) -> None:
        clean_site = str(site_name or "").strip().lower()
        clean_email = str(email or "").strip().lower()
        if not clean_site or not clean_email:
            return
        now_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with interprocess_file_lock(self.meta_file):
            data: Dict[str, Any] = {"by_key": {}, "by_email": {}}
            if self.meta_file.exists():
                try:
                    raw = json.loads(self.meta_file.read_text(encoding="utf-8"))
                    if not isinstance(raw, dict):
                        self.log("error", f"Corrupt accounts_meta.json (non-dict), skipping overwrite: {self.meta_file}")
                        return
                    data["by_key"] = dict(raw.get("by_key") or {}) if isinstance(raw.get("by_key"), dict) else {}
                    data["by_email"] = dict(raw.get("by_email") or {}) if isinstance(raw.get("by_email"), dict) else {}
                except Exception as exc:
                    self.log("error", f"Corrupt accounts_meta.json, refusing to overwrite ({exc})")
                    return
            entry = {"site": clean_site, "created_at": now_ts}
            data["by_email"][clean_email] = entry
            if api_key:
                data["by_key"][f"{clean_email}|{api_key}"] = entry
            atomic_write_text_safe(self.meta_file, json.dumps(data, ensure_ascii=False, indent=2))

    def save_success(self, account: Dict[str, Any], site_name: str = ""):
        api_key = str(account.get("api_key", "") or "").strip()
        password = str(account.get("password", "") or "")
        extra = f"----{api_key}" if api_key and api_key != password else ""
        email = str(account.get("email", "") or "")
        line = f"{email}----{password}----{account.get('username', '')}{extra}\n"
        with interprocess_file_lock(self.success_file):
            with open(self.success_file, "a", encoding="utf-8") as f:
                f.write(line)
        eff_site = str(site_name or account.get("site") or "").strip().lower()
        if eff_site:
            self._record_account_meta(email, api_key if extra else "", eff_site)
        self.log("success", f"Credential saved to {self.success_file}")

    def save_failed(
        self,
        reason: str,
        account: Dict[str, Any],
        snapshot_path: Optional[Path] = None,
        site_name: str = "",
    ):
        snap_info = f" | Snapshot: {snapshot_path.name}" if snapshot_path else ""
        eff_site = str(site_name or account.get("site") or "").strip().lower()
        site_info = f" | Site: {eff_site}" if eff_site else ""
        line = f"{datetime.now().isoformat()} | {reason} | {account}{snap_info}{site_info}\n"
        with interprocess_file_lock(self.failed_file):
            with open(self.failed_file, "a", encoding="utf-8") as f:
                f.write(line)

    @staticmethod
    def _redact_proxy(proxy_url: str) -> str:
        """Hide credentials before a proxy URL reaches the logs."""
        from core.proxy_relay import normalize_proxy

        parts = urlsplit(normalize_proxy(proxy_url))
        if parts.username is None:
            return proxy_url
        host = f"{parts.hostname}:{parts.port}" if parts.port else parts.hostname
        return f"{parts.scheme}://{unquote(parts.username)}:***@{host}"

    def _materialise_proxy(self, proxy_url: str) -> str:
        """
        Chromium cannot perform SOCKS5 username/password auth. When the configured
        proxy is an authenticated socks5:// gateway, start a local no-auth relay
        and hand Chromium the relay URL instead.
        """
        from core.proxy_relay import normalize_proxy

        canonical = normalize_proxy(proxy_url)
        if canonical.lower().startswith(("socks5://", "socks5h://")) and "@" in canonical:
            from core.proxy_relay import start_relay_from_url

            self._proxy_relay = start_relay_from_url(canonical)
            self.log(
                "info",
                f"Authenticated SOCKS5 upstream detected; local relay listening at {self._proxy_relay.url}",
            )
            return self._proxy_relay.url
        return canonical

    def _playwright_proxy(self, proxy_url: str) -> Dict[str, str]:
        """
        Build Playwright's proxy option. Browsers ignore credentials embedded in
        the server URL, so an authenticated HTTP proxy must pass them as the
        separate username/password fields.
        """
        url = self._materialise_proxy(proxy_url)
        parts = urlsplit(url)
        if parts.username is None:
            return {"server": url}
        host = f"{parts.hostname}:{parts.port}" if parts.port else parts.hostname
        return {
            "server": f"{parts.scheme}://{host}",
            "username": unquote(parts.username),
            "password": unquote(parts.password or ""),
        }

    def _stop_proxy_relay(self) -> None:
        if self._proxy_relay is not None:
            try:
                self._proxy_relay.stop()
            finally:
                self._proxy_relay = None

    @staticmethod
    def _resolve_window(browser_cfg: Dict[str, Any]) -> Optional[tuple]:
        """
        Fix the browser window size.

        An unconstrained window inherits the host screen size, which on a large
        display leaves a maximized browser covering the operator's desktop for no
        benefit -- the automation only ever needs a predictable viewport. Default
        to a compact 1280x860 and let `browser.window_width` / `window_height`
        override it.
        """
        try:
            width = int(browser_cfg.get("window_width") or 1280)
            height = int(browser_cfg.get("window_height") or 860)
        except (TypeError, ValueError):
            width, height = 1280, 860
        if width <= 0 or height <= 0:
            return None
        return (width, height)

    def _launch_browser(self, p):
        """Launch browser with calibrated geometry (if available), stealth and genuine Chrome channel."""
        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check"
        ]
        self._calibrated_zoom = None
        lay = None
        if not self.headless and not self._window_explicit:
            try:
                from core.calibrator import DEFAULT_GEOMETRY_PATH, get_window_layout
                if DEFAULT_GEOMETRY_PATH.exists():
                    lay = get_window_layout(0, 1)
            except Exception:
                lay = None
        if lay:
            launch_args.extend([
                f"--window-position={lay['x']},{lay['y']}",
                f"--window-size={lay['width']},{lay['height']}",
            ])
            self._calibrated_zoom = float(lay.get("zoom", 0.85))
        elif self.window:
            launch_args.append(f"--window-size={self.window[0]},{self.window[1]}")
        else:
            launch_args.append("--start-maximized")
        
        launch_kwargs = {
            "headless": self.headless,
            "slow_mo": self.slow_mo,
            "args": launch_args,
            "ignore_default_args": ["--enable-automation"]
        }

        pw_proxy, proxy_label = self._resolve_launch_proxy()
        if pw_proxy:
            self.log("info", f"Using proxy server: {proxy_label}")
            launch_kwargs["proxy"] = pw_proxy

        # Try launching official Google Chrome first if available
        if self.use_chrome_channel:
            try:
                self.log("info", "Attempting to launch official Google Chrome (channel='chrome')...")
                return p.chromium.launch(channel="chrome", **launch_kwargs)
            except Exception as e:
                self.log("warn", f"Official Google Chrome not available ({e}), falling back to bundled Chromium.")

        return p.chromium.launch(**launch_kwargs)

    def _resolve_launch_proxy(self) -> Tuple[Optional[Dict[str, str]], str]:
        """Resolve Playwright proxy dict from built-in proxy pool or config (credentials masked in logs)."""
        if self.proxy_mode == "builtin":
            db_path = self.output_dir / "builtin_proxies.db"
            if db_path.is_file():
                try:
                    from core.proxy_builtin import get_builtin_proxy_store

                    store = get_builtin_proxy_store(db_path)
                    entries = store.list_runtime_entries(browser_only=True, auto_replenish=True)
                    entries = _select_runtime_entries(
                        entries,
                        residential_only=bool((self.config.get("proxy") or {}).get("residential_only", False)),
                    )
                    if entries:
                        picked = entries[0]
                        if picked.get("kind") == "residential_gateway":
                            fresh = store.materialize_gateway_by_id(int(picked["id"]))
                            if fresh:
                                picked = fresh
                        pw_dict = picked.get("playwright_proxy")
                        if isinstance(pw_dict, dict) and pw_dict.get("server"):
                            label = f"builtin:{picked.get('label') or picked.get('id')} ({picked.get('masked_url') or pw_dict['server']})"
                            return pw_dict, label
                except Exception as exc:
                    self.log("warn", f"Built-in proxy pool resolution failed ({exc}); falling back to direct/config.")
            self.log("warn", "Built-in proxy pool has no enabled browser-compatible proxy; falling back.")

        # Configured proxy (or HTTP_PROXY / HTTPS_PROXY env) applies in every mode. Authenticated
        # SOCKS5 goes through the local relay, since browsers cannot do SOCKS5 auth themselves.
        if self.proxy_server:
            return self._playwright_proxy(str(self.proxy_server)), self._redact_proxy(str(self.proxy_server))
        return None, ""

    def _attach_context_ssrf_guard(self, context) -> None:
        """Install browser-level SSRF route & WebSocket guard blocking loopback/LAN/metadata targets."""
        route_fn = getattr(context, "route", None)
        if not callable(route_fn):
            return
        from core.net_guard import validate_public_http_url

        def _http_guard(route) -> None:
            req_url = str(getattr(route.request, "url", "") or "").strip()
            low = req_url.lower()
            if low.startswith(("data:", "about:", "blob:")):
                route.continue_()
                return
            try:
                validate_public_http_url(req_url, resolve_dns=True)
            except Exception:
                try:
                    route.abort("blockedbyclient")
                except Exception:
                    pass
                return
            route.continue_()

        try:
            route_fn("**/*", _http_guard)
        except Exception:
            pass

        ws_route_fn = getattr(context, "route_web_socket", None)
        if callable(ws_route_fn):
            def _ws_guard(ws_route) -> None:
                ws_url = str(getattr(ws_route, "url", "") or "").strip()
                check_url = ws_url
                if check_url.lower().startswith("ws://"):
                    check_url = "http://" + check_url[5:]
                elif check_url.lower().startswith("wss://"):
                    check_url = "https://" + check_url[6:]
                try:
                    validate_public_http_url(check_url, resolve_dns=True)
                except Exception:
                    try:
                        ws_route.close(code=1008, reason="Blocked by SSRF guard")
                    except Exception:
                        pass
                    return
                ws_route.connect_to_server()

            try:
                ws_route_fn("**/*", _ws_guard)
            except Exception:
                pass

    def _prepare_context(self, context) -> None:
        """Per-context guards shared by every engine."""
        if not (self.config.get("browser") or {}).get("allow_private_targets"):
            self._attach_context_ssrf_guard(context)

    def _run_tasks(self, context, adapter_cls: Type[BaseSiteAdapter], count: int, site_name: str) -> int:
        """Shared task loop: one page and one account attempt per iteration."""
        from core.stages import (
            begin_stage_collector,
            clear_stage_collector,
            record_metric,
            snapshot_stage_ms,
            stage_timer,
        )

        success_count = 0
        for idx in range(1, count + 1):
            self.log("info", f"=== Processing task [{idx}/{count}] ===")
            page = context.new_page()
            page.set_default_timeout(self.timeout_ms)
            adapter = None
            task_start = time.time()
            begin_stage_collector()
            _task_ok = False
            _fail_reason = ""

            try:
                adapter = adapter_cls(page, context, self.config)
                with stage_timer("attempt"):
                    ok = adapter.run()
                _task_ok = bool(ok)
                elapsed = round(time.time() - task_start, 2)
                if ok:
                    self.log("success", f"Task [{idx}/{count}] finished successfully in {elapsed}s!")
                    self.save_success(adapter.account_data, site_name=site_name)
                    success_count += 1
                    if not self.headless:
                        time.sleep(2)
                else:
                    snap = self.capture_snapshot(page, f"task_{idx}_failed")
                    self.log("warn", f"Task [{idx}/{count}] failed after {elapsed}s.")
                    _fail_reason = "adapter returned False"
                    self.save_failed("Form submission returned False", adapter.account_data, snap, site_name=site_name)
                    if not self.headless:
                        self.log("info", "Keeping window visible for 5 seconds for review...")
                        time.sleep(5)
            except Exception as e:
                elapsed = round(time.time() - task_start, 2)
                snap = self.capture_snapshot(page, f"task_{idx}_exception")
                self.log("error", f"Task [{idx}/{count}] encountered exception after {elapsed}s: {e}")
                acc_data = getattr(adapter, "account_data", {}) if adapter is not None else {}
                _fail_reason = str(e)[:120]
                self.save_failed(str(e), acc_data, snap, site_name=site_name)
                if not self.headless:
                    self.log("info", "Keeping window visible for 6 seconds before closing...")
                    time.sleep(6)
            finally:
                try:
                    _email = str((getattr(adapter, "account_data", {}) or {}).get("email") or "")
                    record_metric(
                        getattr(self, "output_dir", "results"),
                        site=site_name,
                        email=_email,
                        ok=_task_ok,
                        duration_s=time.time() - task_start,
                        stage_ms=snapshot_stage_ms(),
                        reason=_fail_reason,
                    )
                except Exception:
                    pass
                clear_stage_collector()
                mc = getattr(adapter, "mail_client", None) if adapter is not None else None
                if mc is not None and callable(getattr(mc, "release", None)):
                    try:
                        mc.release()
                    except Exception:
                        pass
                if not self.keep_open:
                    page.close()
            if idx < count:
                try:
                    delay_s = max(0.0, min(120.0, float((self.config.get("defaults") or {}).get("delay_between_s") or 0.0)))
                except (TypeError, ValueError):
                    delay_s = 0.0
                if delay_s > 0:
                    self.log("info", f"Waiting {delay_s:.1f}s cooldown before next account...")
                    time.sleep(delay_s)
        return success_count

    def _hold_browser_open(self) -> None:
        """Block before teardown while keep_open is set; the browser dies with this process."""
        if not self.keep_open:
            return
        self.log("info", "keep_open enabled: browser left open. Press Enter here to close it and exit...")
        try:
            input()
        except (EOFError, KeyboardInterrupt):
            pass

    @staticmethod
    def _camoufox_driver_ready() -> bool:
        """
        Report whether Playwright's Firefox `pageError` serializer is guarded.

        Firefox omits `location` on uncaught page errors, and the unpatched
        bundled driver then dies inside its own listener, killing the whole
        session ("Connection closed while reading from the driver"). The patch
        lives in site-packages (see tools/patch_firefox_pageerror.py) and is
        lost on every Playwright upgrade, so check it at launch and say so out
        loud instead of letting a run die midway for no visible reason.
        """
        try:
            from tools.patch_firefox_pageerror import driver_bundle, status
        except Exception:
            return True  # tooling missing is not worth blocking a run
        try:
            return status(driver_bundle()) == "patched"
        except Exception:
            return True

    def _execute_camoufox(self, adapter_cls: Type[BaseSiteAdapter], count: int, site_name: str) -> int:
        """Drive the run with Camoufox (Firefox) instead of Chromium."""
        from camoufox.sync_api import Camoufox

        if not self._camoufox_driver_ready():
            self.log(
                "warn",
                "Firefox driver is unpatched: an uncaught page error can kill this run. "
                "Run `python tools/patch_firefox_pageerror.py` to guard it.",
            )

        launch: Dict[str, Any] = {"headless": self.headless, "os": "windows", "humanize": True}
        if self.window:
            # Camoufox otherwise generates a random window as large as the
            # spoofed screen; pin it so the window never blankets the desktop.
            launch["window"] = self.window
        pw_proxy, proxy_label = self._resolve_launch_proxy()
        if pw_proxy:
            launch["proxy"] = pw_proxy
            self.log("info", f"Using proxy server: {proxy_label}")

        context_kwargs: Dict[str, Any] = {"locale": self.locale, "no_viewport": True}
        if self.timezone:
            context_kwargs["timezone_id"] = self.timezone

        try:
            with Camoufox(**launch) as browser:
                context = browser.new_context(**context_kwargs)
                try:
                    if self.enable_stealth:
                        apply_stealth_to_context(context, engine="camoufox")
                        self.log("info", "Camoufox engine active; minimal Firefox-safe masking applied.")
                    self._prepare_context(context)
                    success_count = self._run_tasks(context, adapter_cls, count, site_name)
                    self._hold_browser_open()
                finally:
                    context.close()
        finally:
            self._stop_proxy_relay()

        self.log("info", f"Session completed. Success: {success_count}/{count}")
        try:
            from core.run_summary import record as _record_summary

            _record_summary(getattr(self, "output_dir", "results"), site=site_name, log=self.log)
        except Exception:
            pass
        return success_count

    def execute_adapter(self, adapter_cls: Type[BaseSiteAdapter], count: int = 1) -> int:
        success_count = 0
        site_name = _resolve_adapter_site_name(adapter_cls)
        if self.engine == "camoufox" and not self.cdp_endpoint:
            self.log("info", f"Starting automation session (target count: {count}, mode: camoufox engine (headless={self.headless}), stealth: {self.enable_stealth})...")
            return self._execute_camoufox(adapter_cls, count, site_name)

        mode_desc = f"external CDP ({self.cdp_endpoint})" if self.cdp_endpoint else f"desktop browser (headless={self.headless})"
        engine_name, pw_factory = resolve_browser_engine(
            stealth_backend=self.stealth_backend,
            use_chrome_channel=self.use_chrome_channel,
            cdp_endpoint=self.cdp_endpoint,
        )
        self.log("info", f"Starting automation session (target count: {count}, mode: {mode_desc}, engine: {engine_name}, stealth: {self.enable_stealth})...")

        with pw_factory() as p:
            if self.cdp_endpoint:
                self.log("info", f"Connecting to external fingerprint browser at {self.cdp_endpoint}...")
                browser = connect_fingerprint_browser(p, self.cdp_endpoint)
                context = browser.contexts[0] if browser.contexts else browser.new_context(viewport={"width": 1280, "height": 800})
            else:
                browser = self._launch_browser(p)
                # no_viewport and viewport are mutually exclusive in Playwright;
                # the window is already sized via --window-size.
                context = browser.new_context(no_viewport=True)

            if self.enable_stealth:
                apply_stealth_to_context(context)
                self.log("info", "Anti-fingerprint masking scripts injected into context.")

            self._prepare_context(context)

            if getattr(self, "_calibrated_zoom", None) and not self.headless:
                try:
                    from core.calibrator import build_zoom_init_script
                    context.add_init_script(build_zoom_init_script(self._calibrated_zoom))
                except Exception:
                    pass

            success_count = self._run_tasks(context, adapter_cls, count, site_name)
            self._hold_browser_open()

            if not self.cdp_endpoint:
                context.close()
            browser.close()

        self._stop_proxy_relay()
        self.log("info", f"Session completed. Success: {success_count}/{count}")
        if success_count > 0 and not os.environ.get("REGISTERHUB_NO_BANNER", "").strip():
            self.log(
                "info",
                "RegisterHub Community & Pro -> QQ Group: 1130324020 | Discord: https://discord.gg/USnVJ9YQX",
            )
        try:
            from core.run_summary import record as _record_summary

            _record_summary(getattr(self, "output_dir", "results"), site=site_name, log=self.log)
        except Exception:
            pass
        return success_count
