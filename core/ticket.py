"""混合取票与盾探测（开源社区版）。

用途：目标站对纯协议直连返回 `403 verification_required`（Turnstile/reCAPTCHA/CF 5 秒盾）时，
用真机浏览器过盾拿票，再切回纯协议提交——**不花钱、不用付费打码**。

两个入口：
    detect_captcha_widget(url, ...)  → 先判断这站值不值得取票（三分支建议）
    grab_ticket(url, ...)            → 取 token / cf_clearance / cookies / ua

实测依据（2026-12-14）：
- SPA 页面在 `domcontentloaded` 时盾和表单都还没挂出来，必须**沉降轮询**，
  否则会把"有 Turnstile"误判成"页面无盾"；
- Turnstile token 与**出口 IP + UA 绑定**、约 300s 有效、一票一次，
  协议提交必须走同一条代理、同一个 UA。
"""

from __future__ import annotations

import time
from typing import Any

_LAUNCH_ARGS = ["--disable-blink-features=AutomationControlled"]

_DETECT_JS = r"""
() => {
  const q = (sel) => { try { return !!document.querySelector(sel); } catch (e) { return false; } };
  let iframes = [];
  try { iframes = Array.from(document.querySelectorAll('iframe')).map(f => f.src || '').slice(0, 12); } catch (e) {}
  const hasIframe = (needle) => iframes.some(s => (s || '').includes(needle));
  let sitekey = '';
  try {
    const el = document.querySelector('[data-sitekey]');
    if (el) sitekey = el.getAttribute('data-sitekey') || '';
  } catch (e) {}
  let cfChallenge = false;
  try {
    const html = document.documentElement ? document.documentElement.innerHTML : '';
    cfChallenge = /just a moment|challenge-platform|cf-browser-verification/i.test(html || '');
  } catch (e) {}
  return {
    turnstile: q('[name="cf-turnstile-response"]') || q('.cf-turnstile') || hasIframe('challenges.cloudflare.com'),
    hcaptcha: q('[name="h-captcha-response"]') || q('.h-captcha') || hasIframe('hcaptcha.com'),
    recaptcha: q('[name="g-recaptcha-response"]') || q('.g-recaptcha') || hasIframe('recaptcha'),
    cf_challenge: !!cfChallenge,
    sitekey: sitekey,
    has_form: q('form'),
    iframes: iframes,
    url: (document.location && document.location.href) || '',
    title: (document.title || '')
  };
}
"""

_TOKEN_JS = r"""
() => {
  const pick = (sel) => { try { const el = document.querySelector(sel); return el ? (el.value || '') : ''; } catch (e) { return ''; } };
  const ts = pick('[name="cf-turnstile-response"]');
  if (ts && ts.length > 20) return { type: 'cf', token: ts };
  const hc = pick('[name="h-captcha-response"]');
  if (hc && hc.length > 20) return { type: 'hcaptcha', token: hc };
  const rc = pick('[name="g-recaptcha-response"]');
  if (rc && rc.length > 20) return { type: 'recaptcha', token: rc };
  try {
    if (window.turnstile && typeof window.turnstile.getResponse === 'function') {
      const t = window.turnstile.getResponse();
      if (t && t.length > 20) return { type: 'cf', token: t };
    }
  } catch (e) {}
  return null;
}
"""


def _launch_browser(headless: bool):
    """优先 Patchright（零 Runtime.enable 痕迹），回退 Playwright；优先真 Chrome。"""
    pw = None
    factory = None
    try:
        from patchright.sync_api import sync_playwright as factory  # type: ignore
    except Exception:
        factory = None
    if factory is None:
        from playwright.sync_api import sync_playwright as factory  # type: ignore
    pw = factory().start()
    browser = None
    for kwargs in ({"channel": "chrome"}, {}, {"channel": "msedge"}):
        try:
            browser = pw.chromium.launch(headless=headless, args=_LAUNCH_ARGS, **kwargs)
            break
        except Exception:
            continue
    if browser is None:
        pw.stop()
        raise RuntimeError("浏览器启动失败：本机未找到可用的 Chrome / Edge / Chromium")
    return pw, browser


def _close_browser(pw, browser) -> None:
    try:
        if browser is not None:
            browser.close()
    except Exception:
        pass
    try:
        if pw is not None:
            pw.stop()
    except Exception:
        pass


def _new_page(browser, proxy: dict | None):
    kwargs: dict[str, Any] = {}
    if proxy:
        kwargs["proxy"] = proxy
    context = browser.new_context(**kwargs)
    return context, context.new_page()


def _recommendation(markers: dict[str, Any]) -> tuple[str, str]:
    kinds = [k for k in ("turnstile", "hcaptcha", "recaptcha") if markers.get(k)]
    if kinds:
        return "ticket", f"页面存在可交互盾（{'/'.join(kinds)}），真机取票有意义"
    if markers.get("cf_challenge"):
        return "ticket", "页面是 Cloudflare 5 秒盾，可取 cf_clearance（算取票成功）"
    if markers.get("has_form"):
        return "request-fingerprint", "页面无盾但有表单：闸在服务端评分（UA/TLS/请求特征），取票无用"
    return "none", "页面既无盾也无表单：多半不是被拦的那个页面，先换 URL"


def detect_captcha_widget(
    url: str,
    *,
    proxy: dict | None = None,
    timeout_s: int = 30,
    headless: bool = True,
    settle_s: float = 12.0,
) -> dict[str, Any]:
    """检查目标页是否存在可取票的人机盾；SPA 会轮询等 hydrate。"""
    budget = max(10, min(int(timeout_s), 120))
    out: dict[str, Any] = {
        "ok": False, "url": url, "final_url": "", "title": "",
        "markers": {}, "sitekey": "", "recommendation": "none", "reason": "",
    }
    pw = browser = None
    try:
        pw, browser = _launch_browser(headless)
        _context, page = _new_page(browser, proxy)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=budget * 1000)
        except Exception:
            pass

        markers: dict[str, Any] = {}
        deadline = time.time() + min(float(settle_s), max(3.0, budget / 2.0))
        while True:
            try:
                raw = page.evaluate(_DETECT_JS)
                markers = raw if isinstance(raw, dict) else {}
            except Exception:
                markers = {}
            hit = any(bool(markers.get(k)) for k in ("turnstile", "hcaptcha", "recaptcha", "cf_challenge", "has_form"))
            if hit or time.time() >= deadline:
                break
            time.sleep(1.0)
        if not markers:
            try:
                html = (page.content() or "").lower()
            except Exception:
                html = ""
            markers = {
                "turnstile": "cf-turnstile" in html or "challenges.cloudflare.com" in html,
                "hcaptcha": "hcaptcha" in html,
                "recaptcha": "recaptcha" in html,
                "cf_challenge": "just a moment" in html or "challenge-platform" in html,
                "has_form": "<form" in html,
            }

        rec, reason = _recommendation(markers)
        out.update(
            {
                "ok": True,
                "final_url": str(markers.get("url") or getattr(page, "url", "") or ""),
                "title": str(markers.get("title") or ""),
                "markers": {
                    "turnstile": bool(markers.get("turnstile")),
                    "hcaptcha": bool(markers.get("hcaptcha")),
                    "recaptcha": bool(markers.get("recaptcha")),
                    "cf_challenge": bool(markers.get("cf_challenge")),
                    "has_form": bool(markers.get("has_form")),
                    "iframes": list(markers.get("iframes") or [])[:6],
                },
                "sitekey": str(markers.get("sitekey") or ""),
                "recommendation": rec,
                "reason": reason,
            }
        )
        return out
    except Exception as exc:
        out["reason"] = f"探测异常: {str(exc)[:140]}"
        return out
    finally:
        _close_browser(pw, browser)


def grab_ticket(
    url: str,
    *,
    proxy: dict | None = None,
    timeout_s: int = 60,
    headless: bool = False,
    poll_s: float = 1.0,
) -> dict[str, Any]:
    """真机过盾取票：返回 token / cf_clearance / cookies / ua（拿不到就 ok=false）。"""
    budget = max(10, min(int(timeout_s), 300))
    t0 = time.time()
    out: dict[str, Any] = {
        "ok": False, "kind": "", "token": "", "cookies": {},
        "cf_clearance": "", "ua": "", "url": url, "elapsed_s": 0.0,
    }
    pw = browser = None
    try:
        pw, browser = _launch_browser(headless)
        context, page = _new_page(browser, proxy)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=budget * 1000)
        except Exception:
            pass

        token = ""
        kind = ""
        while time.time() - t0 < budget:
            try:
                got = page.evaluate(_TOKEN_JS)
            except Exception:
                got = None
            if isinstance(got, dict) and got.get("token"):
                kind = str(got.get("type") or "cf")
                token = str(got.get("token") or "")
                break
            time.sleep(max(0.2, float(poll_s)))

        try:
            cookies = {c["name"]: c["value"] for c in context.cookies()}
        except Exception:
            cookies = {}
        try:
            ua = str(page.evaluate("navigator.userAgent") or "")
        except Exception:
            ua = ""
        clearance = str(cookies.get("cf_clearance") or "")
        out.update(
            {
                "ok": bool(token or clearance),
                "kind": kind or ("cf_clearance" if clearance else ""),
                "token": token,
                "cookies": cookies,
                "cf_clearance": clearance,
                "ua": ua,
                "elapsed_s": round(time.time() - t0, 1),
            }
        )
        return out
    except Exception as exc:
        out["elapsed_s"] = round(time.time() - t0, 1)
        out["error"] = str(exc)[:200]
        return out
    finally:
        _close_browser(pw, browser)
