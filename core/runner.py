"""
Standard Single-Thread Runner.
Manages browser lifecycle, logging, failure snapshot capture, and account ledger exports.
"""
import os
import sys
import time
from pathlib import Path
from datetime import datetime
from typing import Dict, Any, Type, Optional
from urllib.parse import unquote, urlsplit
from playwright.sync_api import sync_playwright, Page

from core.adapter import BaseSiteAdapter
from core.stealth import apply_stealth_to_context, connect_fingerprint_browser


# ANSI Color formatting
C_GREEN = "\033[92m"
C_YELLOW = "\033[93m"
C_RED = "\033[91m"
C_CYAN = "\033[96m"
C_RESET = "\033[0m"


class StandardRunner:
    """Manages automation execution, failure snapshots, and ledger recording."""

    def __init__(self, config: Dict[str, Any], cdp_endpoint: Optional[str] = None):
        self.config = config
        self.headless = config.get("browser", {}).get("headless", False)
        # Leave the browser window open after the run until the operator
        # presses Enter, so the final page state can be inspected by hand.
        # Only meaningful with a visible window.
        self.keep_open = bool(config.get("browser", {}).get("keep_open", False)) and not self.headless
        self.enable_stealth = config.get("browser", {}).get("enable_stealth", True)
        self.use_chrome_channel = config.get("browser", {}).get("use_chrome_channel", True)
        self.proxy_server = config.get("browser", {}).get("proxy") or os.environ.get("HTTP_PROXY") or os.environ.get("HTTPS_PROXY")
        self._proxy_relay = None
        self.cdp_endpoint = cdp_endpoint or config.get("browser", {}).get("cdp_endpoint")
        # "chrome" (Playwright/Chromium) or "camoufox" (Firefox with native
        # fingerprint masking). Camoufox is the stronger choice when a site runs
        # Trust & Safety fingerprint checks; Chrome is faster and better supported.
        self.engine = (config.get("browser", {}).get("engine") or "chrome").lower()
        self.timezone = config.get("browser", {}).get("timezone") or None
        self.locale = config.get("browser", {}).get("locale") or "en-US"
        self.window = self._resolve_window(config.get("browser", {}) or {})
        self.output_dir = Path(config.get("output_dir", "./results"))
        self.snapshot_dir = self.output_dir / "snapshots"
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        self.success_file = self.output_dir / "accounts.txt"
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

    def save_success(self, account: Dict[str, Any]):
        line = f"{account.get('email', '')}----{account.get('password', '')}----{account.get('username', '')}\n"
        with open(self.success_file, "a", encoding="utf-8") as f:
            f.write(line)
        self.log("success", f"Credential saved to {self.success_file}")

    def save_failed(self, reason: str, account: Dict[str, Any], snapshot_path: Optional[Path] = None):
        snap_info = f" | Snapshot: {snapshot_path.name}" if snapshot_path else ""
        line = f"{datetime.now().isoformat()} | {reason} | {account}{snap_info}\n"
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
        """Launch browser with robust maximization, stealth and genuine Chrome channel."""
        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check"
        ]
        if self.window:
            launch_args.append(f"--window-size={self.window[0]},{self.window[1]}")
        else:
            launch_args.append("--start-maximized")
        
        launch_kwargs = {
            "headless": self.headless,
            "args": launch_args,
            "ignore_default_args": ["--enable-automation"]
        }

        if self.proxy_server:
            launch_kwargs["proxy"] = self._playwright_proxy(self.proxy_server)
            self.log("info", f"Using proxy server: {self._redact_proxy(self.proxy_server)}")

        # Try launching official Google Chrome first if available
        if self.use_chrome_channel:
            try:
                self.log("info", "Attempting to launch official Google Chrome (channel='chrome')...")
                return p.chromium.launch(channel="chrome", **launch_kwargs)
            except Exception as e:
                self.log("warn", f"Official Google Chrome not available ({e}), falling back to bundled Chromium.")

        return p.chromium.launch(**launch_kwargs)

    def _run_tasks(self, context, adapter_cls: Type[BaseSiteAdapter], count: int) -> int:
        """Shared task loop: one page and one account attempt per iteration."""
        success_count = 0
        for idx in range(1, count + 1):
            self.log("info", f"=== Processing task [{idx}/{count}] ===")
            page = context.new_page()
            adapter = adapter_cls(page, context, self.config)
            task_start = time.time()

            try:
                ok = adapter.run()
                elapsed = round(time.time() - task_start, 2)
                if ok:
                    self.log("success", f"Task [{idx}/{count}] finished successfully in {elapsed}s!")
                    self.save_success(adapter.account_data)
                    success_count += 1
                    if not self.headless:
                        time.sleep(2)
                else:
                    snap = self.capture_snapshot(page, f"task_{idx}_failed")
                    self.log("warn", f"Task [{idx}/{count}] failed after {elapsed}s.")
                    self.save_failed("Form submission returned False", adapter.account_data, snap)
                    if not self.headless:
                        self.log("info", "Keeping window visible for 5 seconds for review...")
                        time.sleep(5)
            except Exception as e:
                elapsed = round(time.time() - task_start, 2)
                snap = self.capture_snapshot(page, f"task_{idx}_exception")
                self.log("error", f"Task [{idx}/{count}] encountered exception after {elapsed}s: {e}")
                self.save_failed(str(e), adapter.account_data, snap)
                if not self.headless:
                    self.log("info", "Keeping window visible for 6 seconds before closing...")
                    time.sleep(6)
            finally:
                if not self.keep_open:
                    page.close()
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

    def _execute_camoufox(self, adapter_cls: Type[BaseSiteAdapter], count: int) -> int:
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
        if self.proxy_server:
            launch["proxy"] = self._playwright_proxy(self.proxy_server)
            self.log("info", f"Using proxy server: {self._redact_proxy(self.proxy_server)}")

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
                    success_count = self._run_tasks(context, adapter_cls, count)
                    self._hold_browser_open()
                finally:
                    context.close()
        finally:
            self._stop_proxy_relay()

        self.log("info", f"Session completed. Success: {success_count}/{count}")
        return success_count

    def execute_adapter(self, adapter_cls: Type[BaseSiteAdapter], count: int = 1) -> int:
        success_count = 0
        mode_desc = (
            f"external CDP ({self.cdp_endpoint})" if self.cdp_endpoint
            else f"{self.engine} engine (headless={self.headless})"
        )
        self.log("info", f"Starting automation session (target count: {count}, mode: {mode_desc}, stealth: {self.enable_stealth})...")

        if self.engine == "camoufox" and not self.cdp_endpoint:
            return self._execute_camoufox(adapter_cls, count)

        with sync_playwright() as p:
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

            success_count = self._run_tasks(context, adapter_cls, count)
            self._hold_browser_open()

            context.close()
            browser.close()

        self._stop_proxy_relay()
        self.log("info", f"Session completed. Success: {success_count}/{count}")
        return success_count
