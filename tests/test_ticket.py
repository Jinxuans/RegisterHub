"""开源版取票器：盾探测三分支、SPA 沉降轮询、取票 fail-closed。"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import ticket as tk  # noqa: E402


class _Page:
    def __init__(self, *, markers=None, token=None, ua="UA-TEST", html="<html><form></form></html>") -> None:
        self.markers = markers or {}
        self.token = token
        self.ua = ua
        self.html = html
        self.url = "https://x.test/signup"

    def goto(self, url, **kwargs):
        self.url = url

    def evaluate(self, script, *a, **k):
        if "navigator.userAgent" in script:
            return self.ua
        if "cf-turnstile-response" in script and "getResponse" in script:
            return self.token
        return self.markers

    def content(self):
        return self.html


def _install(monkeypatch, page, cookies=None):
    monkeypatch.setattr(tk, "_launch_browser", lambda headless: (SimpleNamespace(), SimpleNamespace()))
    monkeypatch.setattr(
        tk, "_new_page",
        lambda browser, proxy: (SimpleNamespace(cookies=lambda: cookies or []), page),
    )
    monkeypatch.setattr(tk, "_close_browser", lambda pw, b: None)


def test_detect_turnstile_means_ticket(monkeypatch):
    _install(monkeypatch, _Page(markers={"turnstile": True, "has_form": True, "sitekey": "0xABC", "title": "Sign up"}))
    out = tk.detect_captcha_widget("https://x.test/signup")
    assert out["ok"] is True
    assert out["recommendation"] == "ticket"
    assert out["sitekey"] == "0xABC"


def test_detect_spa_hydration_is_polled(monkeypatch):
    class _Seq(_Page):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def evaluate(self, script, *a, **k):
            if "navigator.userAgent" in script:
                return self.ua
            self.calls += 1
            if self.calls < 3:
                return {}
            return {"turnstile": True, "has_form": True}

    monkeypatch.setattr(tk.time, "sleep", lambda s: None)
    _install(monkeypatch, _Seq())
    out = tk.detect_captcha_widget("https://x.test/signup", timeout_s=20)
    assert out["recommendation"] == "ticket", "SPA 必须轮询等 hydrate，不能立刻判无盾"


def test_detect_no_shield_with_form_is_server_side(monkeypatch):
    _install(monkeypatch, _Page(markers={"has_form": True}))
    out = tk.detect_captcha_widget("https://x.test/signup")
    assert out["recommendation"] == "request-fingerprint"


def test_detect_nothing_found(monkeypatch):
    _install(monkeypatch, _Page(markers={}, html="<html></html>"))
    out = tk.detect_captcha_widget("https://x.test/")
    assert out["recommendation"] == "none"


def test_grab_ticket_returns_token(monkeypatch):
    page = _Page(token={"type": "cf", "token": "T" * 60})
    _install(monkeypatch, page, cookies=[{"name": "cf_clearance", "value": "CLR"}])
    out = tk.grab_ticket("https://x.test/signup", timeout_s=10)
    assert out["ok"] is True
    assert out["kind"] == "cf"
    assert out["token"].startswith("T")
    assert out["cf_clearance"] == "CLR"
    assert out["ua"] == "UA-TEST"


def test_grab_ticket_clearance_only_is_ok(monkeypatch):
    page = _Page(token=None)
    _install(monkeypatch, page, cookies=[{"name": "cf_clearance", "value": "ONLY"}])
    ticks = {"t": 0.0}

    def _time():
        ticks["t"] += 5.0
        return ticks["t"]

    monkeypatch.setattr(tk.time, "time", _time)
    monkeypatch.setattr(tk.time, "sleep", lambda s: None)
    out = tk.grab_ticket("https://x.test", timeout_s=10)
    assert out["ok"] is True and out["kind"] == "cf_clearance"


def test_grab_ticket_fails_closed(monkeypatch):
    page = _Page(token=None)
    _install(monkeypatch, page, cookies=[])
    ticks = {"t": 0.0}

    def _time():
        ticks["t"] += 20.0
        return ticks["t"]

    monkeypatch.setattr(tk.time, "time", _time)
    monkeypatch.setattr(tk.time, "sleep", lambda s: None)
    out = tk.grab_ticket("https://x.test", timeout_s=10)
    assert out["ok"] is False, "拿不到票必须报失败"
