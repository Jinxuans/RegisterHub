"""
Lightweight Captcha & Slider Solver.
Provides humanized bezier slider drag plus anti-misclick Turnstile / reCAPTCHA
auto-solving with invisible-widget/zero-box/OAuth guards, custom turnstile-token
field support, click cooldown, and immediate OAuth redirect abort.
"""
from __future__ import annotations

import ipaddress
import json
import random
import socket
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlsplit

try:
    from playwright.sync_api import Page
except ImportError:  # pragma: no cover - allows headless unit testing without Playwright
    Page = Any  # type: ignore[misc, assignment]


def generate_bezier_track(distance: int) -> List[int]:
    """
    Generate non-linear incremental movement steps imitating human hand inertia:
    fast acceleration initially, slow deceleration near the destination.
    """
    steps: List[int] = []
    current = 0
    mid = distance * 0.7
    v = 0
    t = 0.2

    while current < distance:
        if current < mid:
            a = random.uniform(2.5, 4.0)
        else:
            a = -random.uniform(1.8, 3.2)
        v0 = v
        v = v0 + a * t
        move = int(v0 * t + 0.5 * a * (t ** 2))
        if move <= 0:
            move = 1
        if current + move > distance:
            move = distance - current
        current += move
        steps.append(move)

    # Add slight random micro-tremors around the endpoint
    for _ in range(random.randint(2, 4)):
        steps.append(random.choice([-1, 0, 1]))

    return steps


def simulate_drag(page: Page, slider_selector: str, distance: int):
    """Perform smooth human-like mouse dragging on a slider element."""
    box = page.locator(slider_selector).bounding_box()
    if not box:
        return

    start_x = box["x"] + box["width"] / 2
    start_y = box["y"] + box["height"] / 2

    page.mouse.move(start_x, start_y)
    page.mouse.down()
    time.sleep(random.uniform(0.1, 0.2))

    track = generate_bezier_track(distance)
    cur_x = start_x
    for move_x in track:
        cur_x += move_x
        # minor vertical jitter
        cur_y = start_y + random.uniform(-1.0, 1.0)
        page.mouse.move(cur_x, cur_y)
        time.sleep(random.uniform(0.01, 0.025))

    time.sleep(random.uniform(0.15, 0.3))
    page.mouse.up()


# ---------- Turnstile / reCAPTCHA Anti-Misclick & OAuth Redirect Abort ----------

_OAUTH_CLICK_KEYWORDS: Tuple[str, ...] = ("github", "google", "microsoft", "apple", "oauth")
_OAUTH_REDIRECT_MARKERS: Tuple[str, ...] = (
    "github.com/login",
    "accounts.google.com",
    "login.microsoftonline.com",
    "appleid.apple.com",
)

_READ_TURNSTILE_ONLY_JS = """() => {
    const selectors = [
        'input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"]',
        'input[name="turnstile-token"], textarea[name="turnstile-token"]',
        'input[name*="turnstile"], textarea[name*="turnstile"]',
    ];
    for (const sel of selectors) {
        const els = document.querySelectorAll(sel);
        for (const el of els) {
            const nm = (el.getAttribute('name') || '').toLowerCase();
            if (/site[_-]?key|theme|size|callback|action|lang/i.test(nm)) continue;
            const val = (el.value || '').trim();
            if (val && val.length > 20) return val;
        }
    }
    return '';
}"""

_READ_CAPTCHA_TOKEN_JS = """() => {
    const groups = [
        ['cf', 'input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"]'],
        ['cf', 'input[name="turnstile-token"], textarea[name="turnstile-token"]'],
        ['cf', 'input[name*="turnstile"], textarea[name*="turnstile"]'],
        ['recaptcha', 'textarea[name="g-recaptcha-response"], input[name="g-recaptcha-response"]'],
        ['recaptcha', 'textarea[name*="recaptcha"], input[name*="recaptcha"]'],
    ];
    for (const [kind, sel] of groups) {
        const els = document.querySelectorAll(sel);
        for (const el of els) {
            const nm = (el.getAttribute('name') || '').toLowerCase();
            if (/site[_-]?key|theme|size|callback|action|lang/i.test(nm)) continue;
            const val = (el.value || '').trim();
            if (val && val.length > 20) return { type: kind, token: val, name: nm };
        }
    }
    if (window.grecaptcha && typeof window.grecaptcha.getResponse === 'function') {
        try {
            const resp = (window.grecaptcha.getResponse() || '').trim();
            if (resp && resp.length > 20) return { type: 'recaptcha', token: resp, name: 'grecaptcha' };
        } catch (e) {}
    }
    return null;
}"""

_INSPECT_CAPTCHA_EL_JS = """el => {
    const cs = window.getComputedStyle ? window.getComputedStyle(el) : null;
    const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    const hidden = Boolean(
        cs && (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') < 0.05)
    );
    const parent = el.parentElement;
    const pCs = parent && window.getComputedStyle ? window.getComputedStyle(parent) : null;
    const parentHidden = Boolean(
        pCs && (pCs.display === 'none' || pCs.visibility === 'hidden' || parseFloat(pCs.opacity || '1') < 0.05)
    );
    const parts = [];
    for (const n of [el, parent]) {
        if (!n) continue;
        const tag = (n.tagName || '').toUpperCase();
        if (n === el || !['BODY', 'HTML', 'MAIN', 'FORM'].includes(tag)) {
            const txt = (n.innerText || n.textContent || '').trim();
            if (txt && txt.length <= 160) parts.push(txt);
        }
        for (const attr of ['aria-label', 'title', 'id', 'name', 'href', 'data-provider', 'data-testid']) {
            const v = n.getAttribute ? n.getAttribute(attr) : '';
            if (v) parts.push(v);
        }
    }
    const tag = (el.tagName || '').toLowerCase();
    const src = (el.getAttribute && el.getAttribute('src')) || '';
    const isCaptchaIframe = tag === 'iframe' && /cloudflare|turnstile|recaptcha/i.test(src + ' ' + ((el.getAttribute && el.getAttribute('title')) || ''));
    return {
        hidden: hidden || parentHidden,
        width: rect ? rect.width : 0,
        height: rect ? rect.height : 0,
        isCaptchaIframe,
        labelText: parts.join(' ').slice(0, 400),
    };
}"""

_HIT_TEST_POINT_JS = """([x, y]) => {
    const el = document.elementFromPoint(x, y);
    if (!el) return { found: false };
    const tag = (el.tagName || '').toLowerCase();
    const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    const interactive = el.closest ? el.closest('a, button, [role="button"]') : null;
    const checkNodes = [el];
    if (interactive && interactive !== el) checkNodes.push(interactive);
    if (el.parentElement && el.parentElement.tagName && !['BODY', 'HTML', 'MAIN', 'FORM'].includes(el.parentElement.tagName.toUpperCase())) {
        checkNodes.push(el.parentElement);
    }
    const parts = [];
    for (const n of checkNodes) {
        const txt = (n.innerText || n.textContent || '').trim();
        if (txt && txt.length <= 160) parts.push(txt);
        for (const attr of ['aria-label', 'title', 'href', 'data-provider', 'data-testid', 'name', 'id']) {
            const v = n.getAttribute ? n.getAttribute(attr) : '';
            if (v) parts.push(v);
        }
    }
    const src = (el.getAttribute && el.getAttribute('src')) || '';
    const isCaptchaIframe = tag === 'iframe' && /cloudflare|turnstile|recaptcha/i.test(src + ' ' + ((el.getAttribute && el.getAttribute('title')) || ''));
    return {
        found: true,
        tag,
        isCaptchaIframe,
        isInteractive: Boolean(interactive || tag === 'a' || tag === 'button'),
        width: rect ? rect.width : 0,
        height: rect ? rect.height : 0,
        labelText: parts.join(' ').slice(0, 400),
    };
}"""


def _captcha_log(msg: str) -> None:
    print(f"[CAPTCHA] {msg}")


def _is_oauth_redirect_url(url: str) -> Optional[str]:
    low = str(url or "").strip().lower()
    if not low:
        return None
    for marker in _OAUTH_REDIRECT_MARKERS:
        if marker in low:
            return marker
    return None


def _is_invisible_recaptcha_frame(url: str) -> bool:
    low = str(url or "").strip().lower()
    if "recaptcha" not in low:
        return False
    return (
        "size=invisible" in low
        or "/bframe" in low
        or "/recaptcha/api2/clr" in low
        or "/recaptcha/enterprise/clr" in low
    )


def _is_valid_visible_box(box: Any, min_width: float = 10.0, min_height: float = 10.0) -> bool:
    if not isinstance(box, dict):
        return False
    vals: List[float] = []
    for key in ("x", "y", "width", "height"):
        v = box.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return False
        vals.append(float(v))
    x, y, w, h = vals
    if w < min_width or h < min_height:
        return False
    if (x + w) <= 0.0 or (y + h) <= 0.0:
        return False
    return True


def _looks_like_oauth_label(label_text: str, *, is_captcha_iframe: bool = False) -> Optional[str]:
    low = str(label_text or "").strip().lower()
    if not low:
        return None
    for kw in _OAUTH_CLICK_KEYWORDS:
        if kw == "google" and is_captcha_iframe and "recaptcha" in low:
            continue
        if kw in low:
            return kw
    return None


def _read_captcha_token(page: Any) -> Optional[Tuple[str, str]]:
    try:
        res = page.evaluate(_READ_CAPTCHA_TOKEN_JS)
    except Exception:
        return None
    if isinstance(res, dict):
        tok = str(res.get("token") or "").strip()
        if len(tok) > 20:
            return str(res.get("type") or "cf"), tok
    elif isinstance(res, str) and len(res.strip()) > 20:
        return "captcha", res.strip()
    return None


def _inspect_captcha_element(el: Any) -> Optional[Dict[str, Any]]:
    try:
        if hasattr(el, "is_visible") and not el.is_visible():
            return {"hidden": True, "width": 0, "height": 0, "isCaptchaIframe": False, "labelText": ""}
    except Exception:
        pass
    try:
        if hasattr(el, "evaluate"):
            meta = el.evaluate(_INSPECT_CAPTCHA_EL_JS)
            if isinstance(meta, dict):
                return meta
    except Exception:
        pass
    return None


def _is_click_point_safe(page: Any, cx: float, cy: float) -> Tuple[bool, str]:
    if cx < 0.0 or cy < 0.0:
        return False, f"目标坐标 ({cx:.1f}, {cy:.1f}) 位于可视区域外"
    try:
        hit = page.evaluate(_HIT_TEST_POINT_JS, [cx, cy])
    except Exception:
        return True, ""
    if not isinstance(hit, dict):
        return True, ""
    if hit.get("found") is False:
        return False, f"目标坐标 ({cx:.1f}, {cy:.1f}) 处无可见元素"
    if "width" in hit and "height" in hit:
        w = float(hit.get("width") or 0.0)
        h = float(hit.get("height") or 0.0)
        if w < 10.0 or h < 10.0:
            return False, f"目标坐标 ({cx:.1f}, {cy:.1f}) 命中未渲染/极小元素 ({w:.1f}x{h:.1f})"
    label_txt = str(hit.get("labelText") or "")
    is_cap_iframe = bool(hit.get("isCaptchaIframe"))
    oauth_kw = _looks_like_oauth_label(label_txt, is_captcha_iframe=is_cap_iframe)
    if oauth_kw:
        return False, f"目标坐标 ({cx:.1f}, {cy:.1f}) 命中疑似 OAuth 登录按钮 ({oauth_kw}): {label_txt[:80]}"
    return True, ""


def _page_is_closed(page: Any) -> bool:
    fn = getattr(page, "is_closed", None)
    if callable(fn):
        try:
            return bool(fn())
        except Exception:
            return False
    return False


def cf_token_present(page: Any) -> bool:
    """Turnstile 通过后，页面里会出现 cf-turnstile-response / turnstile-token 等隐藏域且带有效 token 值。"""
    try:
        val = page.evaluate(_READ_TURNSTILE_ONLY_JS)
        if isinstance(val, bool):
            return val
        return bool(isinstance(val, str) and len(val.strip()) > 20)
    except Exception:
        return False


def cf_solved(page: Any, keywords: str = "") -> bool:
    """检查是否已真实通过 Turnstile（真 Token 已回填，或验证码 frame 内出现 Success! 文案）。"""
    del keywords
    if cf_token_present(page):
        return True
    for f in getattr(page, "frames", ()) or ():
        u = str(getattr(f, "url", "") or "").lower()
        if "challenges.cloudflare.com" not in u and "turnstile" not in u:
            continue
        try:
            if f.locator("text='Success!'").count() > 0:
                return True
            if f.locator("#success, .success").count() > 0:
                return True
        except Exception:
            pass
    return False


def auto_solve_turnstile_or_recaptcha(
    page: Page,
    max_wait: int = 30,
    submit_keywords: str = "Create account|Sign in|Continue|Verify|Send",
    click_cooldown: float = 5.0,
) -> Optional[str]:
    """全自动安全求解 Cloudflare Turnstile / Google reCAPTCHA / 5s 盾。

    内置防误触与跳转止损守卫：
      - 严格跳过不可见 reCAPTCHA（size=invisible / bframe / clr）、零尺寸或极小元素及疑似 OAuth 登录按钮；
      - 支持标准 cf-turnstile-response / g-recaptcha-response 与自定义 turnstile-token / name*="turnstile" 隐藏域；
      - 点击冷却（默认 5.0s）防止 Turnstile PoW 核验期间连点重置；
      - 检测到 GitHub / Google / Microsoft / Apple OAuth 异常跳转立即中止并返回 None。

    返回有效 Token 字符串；若验证码 frame 内已确认通过但未暴露隐藏域，返回 'OK'；
    超时、遇异常 OAuth 跳转或页面关闭返回 None。
    """
    start_t = time.time()
    offsets = [45, 30, 50, 28]
    idx = 0
    clicks = 0
    last_click_t: Optional[float] = None
    eff_cooldown = max(0.0, float(click_cooldown))

    def _abort_if_oauth_redirect() -> bool:
        cur_url = str(getattr(page, "url", "") or "")
        oauth_hit = _is_oauth_redirect_url(cur_url)
        if oauth_hit:
            _captcha_log(
                f"检测到异常 OAuth 跳转 ({oauth_hit}): {cur_url[:160]}，疑似误触第三方登录按钮，立即中止人机验证轮询"
            )
            return True
        return False

    while time.time() - start_t < max_wait:
        if _page_is_closed(page):
            return None
        if _abort_if_oauth_redirect():
            return None

        # 1. 快速检查页面是否已有生成的有效 Token（兼容自定义 turnstile-token / name*="turnstile" 隐藏域）
        found_tok = _read_captcha_token(page)
        if found_tok:
            tok_kind, tok_val = found_tok
            _captcha_log(f"已捕获有效人机 Token ({tok_kind})")
            return tok_val

        # 2. 检查是否已通过（真 token 已回填，或验证码 frame 内出现 Success 文案）
        if cf_solved(page, submit_keywords):
            found_after = _read_captcha_token(page)
            if found_after:
                return found_after[1]
            return "OK"

        # 3. 冷却期内不重复盲点（防止在 Turnstile PoW 核验期间连点导致重置），仅持续轮询 token 与跳转
        if last_click_t is not None and (time.time() - last_click_t) < eff_cooldown:
            time.sleep(0.5)
            continue

        # 4. 定位可见且可点击的 CF Turnstile / reCAPTCHA / 5s 盾 iframe（严禁盲点不可见 reCAPTCHA 或零尺寸元素）
        target_frames: List[Tuple[Any, Dict[str, Any], bool]] = []
        for f in getattr(page, "frames", ()) or ():
            u = str(getattr(f, "url", "") or "").lower()
            if not any(k in u for k in ("challenges.cloudflare.com", "turnstile", "recaptcha", "google.com/recaptcha")):
                continue
            if _is_invisible_recaptcha_frame(u):
                continue
            try:
                fe = f.frame_element()
                box = fe.bounding_box()
                if not _is_valid_visible_box(box, min_width=10.0, min_height=10.0):
                    continue
                meta = _inspect_captcha_element(fe)
                if meta is not None:
                    if meta.get("hidden"):
                        continue
                    if "width" in meta and "height" in meta:
                        if float(meta.get("width") or 0.0) < 10.0 or float(meta.get("height") or 0.0) < 10.0:
                            continue
                    oauth_kw = _looks_like_oauth_label(
                        str(meta.get("labelText") or ""),
                        is_captcha_iframe=bool(meta.get("isCaptchaIframe", True)),
                    )
                    if oauth_kw:
                        _captcha_log(f"跳过疑似 OAuth 关联元素 ({oauth_kw})，避免误点第三方登录")
                        continue
                is_cf = "cloudflare" in u or "turnstile" in u
                target_frames.append((f, box, is_cf))
            except Exception:
                pass

        # 5. 若未找到 iframe，检查主 DOM 的 5s 盾或 challenge-stage
        if not target_frames and hasattr(page, "locator"):
            try:
                cf_stage = page.locator("#challenge-stage, #challenge-running, .ctp-checkbox-label").first
                if cf_stage.count() > 0 and cf_stage.is_visible():
                    box = cf_stage.bounding_box()
                    if _is_valid_visible_box(box, min_width=10.0, min_height=10.0):
                        meta = _inspect_captcha_element(cf_stage)
                        skip_stage = False
                        if meta is not None:
                            if meta.get("hidden"):
                                skip_stage = True
                            elif _looks_like_oauth_label(str(meta.get("labelText") or ""), is_captcha_iframe=False):
                                skip_stage = True
                        if not skip_stage:
                            target_frames.append((None, box, True))
            except Exception:
                pass

        if not target_frames:
            try:
                page.mouse.wheel(0, 150)
                time.sleep(0.1)
                page.mouse.wheel(0, -150)
            except Exception:
                pass
            time.sleep(0.5)
            continue

        # 6. 选取首个命中点安全校验通过的目标执行物理坐标点击
        clicked_target: Optional[Tuple[Any, Dict[str, Any], bool, float, float]] = None
        for f_obj, box, is_cf in target_frames:
            raw_dx = offsets[idx % len(offsets)] if is_cf else 28
            dx = min(float(raw_dx), max(5.0, float(box["width"]) - 5.0))
            cx = float(box["x"]) + dx
            cy = float(box["y"]) + (float(box["height"]) / 2.0)
            safe, reason = _is_click_point_safe(page, cx, cy)
            if not safe:
                _captcha_log(f"拦截不安全盲点点击: {reason}")
                continue
            clicked_target = (f_obj, box, is_cf, cx, cy)
            break

        if clicked_target is None:
            time.sleep(0.5)
            continue

        f_obj, _box, is_cf, cx, cy = clicked_target
        idx += 1
        clicks += 1
        last_click_t = time.time()

        _captcha_log(
            f"自动点击人机复选框: 坐标 ({cx:.1f}, {cy:.1f}), 盾类型: {'Cloudflare' if is_cf else 'reCAPTCHA'} [第 {clicks} 次]"
        )

        try:
            page.mouse.move(cx, cy, steps=random.randint(4, 7))
            time.sleep(random.uniform(0.06, 0.12))
            page.mouse.click(cx, cy)
        except Exception as e:
            _captcha_log(f"坐标点击异常: {e}")

        # 7. 同时尝试穿透 Frame 内部点击可见复选框元素（严禁盲点 body）
        if f_obj is not None and hasattr(f_obj, "locator"):
            try:
                inner_cb = f_obj.locator(
                    "#recaptcha-anchor, .recaptcha-checkbox, .ctp-checkbox-label, input[type='checkbox'], #challenge-stage"
                ).first
                if inner_cb.count() > 0:
                    inner_box = inner_cb.bounding_box()
                    if _is_valid_visible_box(inner_box, min_width=10.0, min_height=10.0):
                        inner_meta = _inspect_captcha_element(inner_cb)
                        inner_safe = True
                        if inner_meta is not None:
                            if inner_meta.get("hidden") or _looks_like_oauth_label(
                                str(inner_meta.get("labelText") or ""), is_captcha_iframe=False
                            ):
                                inner_safe = False
                        if inner_safe:
                            inner_cb.click(timeout=1000)
            except Exception:
                pass

        # 点击后等待并轮询 token 变化与异常 OAuth 跳转
        for _ in range(4):
            time.sleep(0.5)
            if _page_is_closed(page):
                return None
            if _abort_if_oauth_redirect():
                return None
            found_tok = _read_captcha_token(page)
            if found_tok:
                _captcha_log(f"人机验证自动点击成功，已提取有效 Token ({found_tok[0]})")
                return found_tok[1]
            if cf_solved(page, submit_keywords):
                found_after = _read_captcha_token(page)
                if found_after:
                    return found_after[1]
                return "OK"

    _captcha_log(f"自动点击 {clicks} 次未能在 {max_wait}s 内完成验证")
    return None


_PUBLIC_IP_CACHE: Dict[str, str] = {}
_PUBLIC_IP_LOCK = threading.Lock()


def public_ip_of_host(host: str, timeout: float = 8.0) -> str:
    """Resolve real public IPv4 A record via DoH first (bypassing TUN/Fake-IP 198.18.x)."""
    clean = (host or "").strip()
    if not clean:
        return ""
    try:
        ip_obj = ipaddress.ip_address(clean)
        return str(ip_obj)
    except ValueError:
        pass
    with _PUBLIC_IP_LOCK:
        if clean in _PUBLIC_IP_CACHE:
            return _PUBLIC_IP_CACHE[clean]
    ip = ""
    try:
        req = urllib.request.Request(
            f"https://dns.google/resolve?name={clean}&type=A",
            headers={"Accept": "application/dns-json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        for ans in data.get("Answer") or []:
            if int(ans.get("type", 0)) == 1 and ans.get("data"):
                ip = str(ans["data"]).strip()
                break
    except Exception:
        ip = ""
    if not ip:
        try:
            ip = socket.gethostbyname(clean)
        except Exception:
            ip = ""
    if ip:
        with _PUBLIC_IP_LOCK:
            _PUBLIC_IP_CACHE[clean] = ip
    return ip


def _is_non_public_host(host: str) -> bool:
    h = (host or "").strip().lower()
    if not h or h in ("localhost", "::1"):
        return True
    try:
        addr = ipaddress.ip_address(h)
        return bool(addr.is_loopback or addr.is_private or addr.is_link_local or addr.is_reserved)
    except ValueError:
        return False


def resolve_public_upstream(
    proxy_url: str,
    *,
    nodes_file: Optional[Path] = None,
) -> Optional[Dict[str, str]]:
    """Resolve a public upstream proxy URL (or entry in nodes_file) for proxy-aligned captcha solving."""
    raw = (proxy_url or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = f"http://{raw}"
    try:
        sp = urlsplit(raw)
        host = (sp.hostname or "").strip()
        port = sp.port
        scheme = (sp.scheme or "http").lower()
        login = unquote(sp.username) if sp.username is not None else ""
        password = unquote(sp.password) if sp.password is not None else ""
    except Exception:
        return None

    candidates: List[Tuple[str, str, str, str, str]] = []
    if host and port and not _is_non_public_host(host):
        candidates.append((scheme, host, str(port), login, password))
    if nodes_file:
        nf = Path(nodes_file)
        if nf.is_file():
            for line in nf.read_text(encoding="utf-8", errors="ignore").splitlines():
                ln = line.strip().split("#", 1)[0].strip()
                if not ln.startswith(("socks5://", "http://", "https://")):
                    continue
                try:
                    nsp = urlsplit(ln)
                    nh = (nsp.hostname or "").strip()
                    np = nsp.port
                    if nh and np and not _is_non_public_host(nh):
                        candidates.append((
                            nsp.scheme.lower(),
                            nh,
                            str(np),
                            unquote(nsp.username) if nsp.username is not None else "",
                            unquote(nsp.password) if nsp.password is not None else "",
                        ))
                except Exception:
                    continue

    for c_scheme, c_host, c_port, c_login, c_pwd in candidates:
        ip = public_ip_of_host(c_host)
        if not ip or _is_non_public_host(ip):
            continue
        out: Dict[str, str] = {
            "type": "socks5" if "socks5" in c_scheme else "http",
            "address": ip,
            "port": c_port,
            "login": c_login,
            "password": c_pwd,
        }
        if port:
            out["source_port"] = str(port)
        return out
    return None


def build_solver_proxy_fields(proxy_url: str) -> Dict[str, Any]:
    """Convert a public proxy URL into remote captcha task proxy fields (empty dict for loopback/direct)."""
    if not proxy_url:
        return {}
    up = resolve_public_upstream(proxy_url)
    if not up:
        return {}
    fields: Dict[str, Any] = {
        "proxyType": up["type"],
        "proxyAddress": up["address"],
        "proxyPort": int(up["port"]),
    }
    if up.get("login"):
        fields["proxyLogin"] = up["login"]
    if up.get("password"):
        fields["proxyPassword"] = up["password"]
    return fields
