"""
Heuristic Form Inspector Pro.
Scans modern web registration forms, detecting inputs, TOS checkboxes,
verification code fields, and step-wizard controls.
"""
from typing import Any, Dict, List, Optional
try:
    from playwright.sync_api import Page
except ImportError:  # pragma: no cover - stdlib-safe import when playwright is absent
    Page = Any  # type: ignore[misc, assignment]


DOM_CAPTCHA_SCANNER_JS = """() => {
    const found = {
        turnstile: [],
        recaptcha: [],
        hcaptcha: [],
        visibility: { turnstile: [], recaptcha: [], hcaptcha: [] },
    };
    const pushUniq = (arr, v) => { if (v && !arr.includes(v)) arr.push(v); };
    const pushVis = (provider, item) => {
        if (found.visibility[provider] && found.visibility[provider].length < 8) {
            found.visibility[provider].push(item);
        }
    };
    for (const el of document.querySelectorAll('[data-sitekey]')) {
        const key = (el.getAttribute('data-sitekey') || '').trim();
        const cls = (el.className || '').toString().toLowerCase();
        const size = (el.getAttribute('data-size') || '').trim().toLowerCase();
        const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : { width: 0, height: 0 };
        const rec = {
            source: 'widget',
            size,
            width: Math.round(el.offsetWidth || rect.width || 0),
            height: Math.round(el.offsetHeight || rect.height || 0),
        };
        if (!key) continue;
        if (cls.includes('turnstile') || cls.includes('cf-')) {
            pushUniq(found.turnstile, key);
            pushVis('turnstile', rec);
        } else if (cls.includes('h-captcha') || cls.includes('hcaptcha')) {
            pushUniq(found.hcaptcha, key);
            pushVis('hcaptcha', rec);
        } else if (cls.includes('recaptcha') || cls.includes('g-')) {
            pushUniq(found.recaptcha, key);
            pushVis('recaptcha', rec);
        } else {
            pushUniq(found.turnstile, key);
            pushVis('turnstile', rec);
        }
    }
    for (const ifr of document.querySelectorAll('iframe[src]')) {
        const src = ifr.getAttribute('src') || '';
        const low = src.toLowerCase();
        const rect = ifr.getBoundingClientRect ? ifr.getBoundingClientRect() : { width: 0, height: 0 };
        const w = Math.round(ifr.offsetWidth || rect.width || 0);
        const h = Math.round(ifr.offsetHeight || rect.height || 0);
        const isChallenge = low.includes('frame=challenge') || low.includes('bframe') || low.includes('/challenge');
        try {
            const u = new URL(src, window.location.href);
            if (low.includes('challenges.cloudflare.com') || low.includes('turnstile')) {
                const m = src.match(/0x[0-9A-Za-z_-]{10,}/);
                pushUniq(found.turnstile, u.searchParams.get('sitekey') || (m ? m[0] : 'detected'));
                pushVis('turnstile', { source: 'iframe', width: w, height: h, frame_type: isChallenge ? 'challenge' : 'widget' });
            } else if (low.includes('recaptcha')) {
                pushUniq(found.recaptcha, u.searchParams.get('k') || u.searchParams.get('render') || 'detected');
                pushVis('recaptcha', { source: 'iframe', width: w, height: h, frame_type: isChallenge ? 'challenge' : 'widget' });
            } else if (low.includes('hcaptcha')) {
                pushUniq(found.hcaptcha, u.searchParams.get('sitekey') || 'detected');
                pushVis('hcaptcha', { source: 'iframe', width: w, height: h, frame_type: isChallenge ? 'challenge' : 'widget' });
            }
        } catch (e) {}
    }
    for (const sc of document.querySelectorAll('script[src]')) {
        const src = sc.getAttribute('src') || '';
        const low = src.toLowerCase();
        if (low.includes('challenges.cloudflare.com/turnstile')) pushUniq(found.turnstile, 'script');
        if (low.includes('recaptcha')) {
            const m = src.match(/[?&]render=([^&]+)/);
            pushUniq(found.recaptcha, (m && m[1] !== 'explicit') ? m[1] : 'script');
        }
        if (low.includes('hcaptcha.com')) pushUniq(found.hcaptcha, 'script');
    }
    return found;
}"""


def classify_captcha_visibility(
    captcha_scan: Optional[Dict[str, Any]],
    asset_urls: Optional[List[str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Classify Turnstile / hCaptcha / reCAPTCHA widgets as visible challenge, visible widget, invisible, or script_only."""
    scan = captcha_scan if isinstance(captcha_scan, dict) else {}
    vis_map = scan.get("visibility") if isinstance(scan.get("visibility"), dict) else {}
    urls_low = [str(u or "").lower() for u in (asset_urls or []) if u]
    has_hcaptcha_tip_imgs = any("hcaptcha" in u and ("/tip/" in u or "imgs" in u) for u in urls_low)
    has_recaptcha_bframe = any("recaptcha" in u and "bframe" in u for u in urls_low)

    out: Dict[str, Dict[str, Any]] = {}
    for provider in ("hcaptcha", "turnstile", "recaptcha"):
        keys = [str(k) for k in (scan.get(provider) or []) if k]
        recs = [r for r in (vis_map.get(provider) or []) if isinstance(r, dict)]
        if not keys and not recs:
            continue
        iframes = [r for r in recs if r.get("source") == "iframe"]
        sizes = {str(r.get("size") or "").lower() for r in recs if r.get("size")}
        max_w = max((int(r.get("width") or 0) for r in recs), default=0)
        max_h = max((int(r.get("height") or 0) for r in recs), default=0)
        has_challenge_frame = any(
            r.get("frame_type") == "challenge" and (int(r.get("width") or 0) > 0 or int(r.get("height") or 0) > 0)
            for r in iframes
        )

        if provider == "hcaptcha":
            if has_hcaptcha_tip_imgs or has_challenge_frame or any(int(r.get("width") or 0) > 120 and int(r.get("height") or 0) > 120 for r in iframes):
                mode = "visible_challenge"
                verdict = "可见图片挑战窗（外部 invisible token 注入无效，需评估代理或人工协同）"
            elif "invisible" in sizes or (iframes and all(int(r.get("width") or 0) == 0 and int(r.get("height") or 0) == 0 for r in iframes)):
                mode = "invisible"
                verdict = "隐形/零宽 hCaptcha"
            elif max_w > 0 and max_h > 0:
                mode = "visible_widget"
                verdict = "可见 hCaptcha 复选框组件"
            else:
                mode = "script_only"
                verdict = "仅检测到脚本或 sitekey（需结合触发提交后形态判定）"
        elif provider == "turnstile":
            if "invisible" in sizes or (iframes and all(int(r.get("width") or 0) == 0 and int(r.get("height") or 0) == 0 for r in iframes)):
                mode = "invisible"
                verdict = "隐形 Turnstile（建议真实 Chrome 原生过盾）"
            elif max_w > 0 and max_h > 0:
                mode = "visible_widget"
                verdict = "可见 Turnstile 组件（建议真实 Chrome 离屏取票或人工协同）"
            else:
                mode = "script_only"
                verdict = "仅检测到脚本或 sitekey（建议真实 Chrome 探测动态形态）"
        else:
            if has_recaptcha_bframe or has_challenge_frame or any(int(r.get("width") or 0) > 120 and int(r.get("height") or 0) > 120 for r in iframes):
                mode = "visible_challenge"
                verdict = "可见 reCAPTCHA 挑战窗（v2 图形题）"
            elif "invisible" in sizes or (iframes and all(int(r.get("width") or 0) == 0 and int(r.get("height") or 0) == 0 for r in iframes)):
                mode = "invisible"
                verdict = "隐形 reCAPTCHA（v3 / invisible）"
            elif max_w > 0 and max_h > 0:
                mode = "visible_widget"
                verdict = "可见 reCAPTCHA 复选框组件"
            else:
                mode = "script_only"
                verdict = "仅检测到脚本或 sitekey"

        out[provider] = {
            "mode": mode,
            "max_width": max_w,
            "max_height": max_h,
            "verdict": verdict,
        }
    return out


def classify_route_advice(signals: List[str], final_url: str = "", html: str = "") -> Dict[str, Any]:
    """Recommend fast protocol lane vs guarded verification lane from site probe signals."""
    sig_low = {str(s or "").lower() for s in signals}
    low_url = (final_url or "").lower()
    low_html = (html or "").lower()
    has_hcap = any("hcaptcha" in s for s in sig_low)
    has_recap = any("recaptcha" in s for s in sig_low)
    has_turn = any("turnstile" in s for s in sig_low)
    has_cf = any("cloudflare managed waf" in s or "cf-challenge" in s for s in sig_low)
    is_workos = "workos" in low_url or "authkit" in low_url or "workos" in low_html
    is_b2b = any(k in low_html for k in ("work email", "business email", "join waitlist", "request access"))

    pre_checks: List[str] = []
    if is_workos:
        pre_checks.append("命中 WorkOS/AuthKit：每号建议使用独立出口 IP 与真实 Chrome")
    if has_hcap or has_recap:
        kind = "hCaptcha" if has_hcap else "reCAPTCHA"
        pre_checks.append(f"检测到 {kind}：先核对可见/隐形形态与代理纯净度后再编写自动提交")
    elif has_turn or has_cf:
        pre_checks.append("检测到 Turnstile / CF WAF：优先真机 Chrome + stealth_backend 过盾，避免盲试请求")
    if is_b2b:
        pre_checks.append("检测到企业邮箱或 Waitlist 特征：需完整提交验证码确认进入工作区后再判成功")

    lane = "guarded" if (has_hcap or has_recap or has_cf or is_workos or is_b2b) else "fast"
    captcha_policy = (
        "on_demand_check_visibility_first"
        if (has_hcap or has_recap)
        else ("free_browser_native_first" if (has_turn or has_cf) else "none")
    )
    summary = (
        "快通道（低阻常规站）：可直接抓取注册接口并复用标准协议底座快速验证。"
        if lane == "fast"
        else "防护通道（存在人机/高风控特征）：先核对 pre_checks 与 captcha_visibility 再写适配器。"
    )
    return {
        "lane": lane,
        "summary": summary,
        "captcha_policy": captcha_policy,
        "pre_checks": pre_checks,
    }


class FormInspector:
    """Enhanced heuristic scanner for web registration forms."""

    def __init__(self, page: Page):
        self.page = page

    def detect_inputs(self) -> Dict[str, Optional[str]]:
        """
        Analyze page DOM and return discovered selectors for standard fields:
        email, password, confirm_password, username, fullname, verification_code,
        terms_checkbox, and submit button.
        """
        results: Dict[str, Optional[str]] = {
            "email": None,
            "password": None,
            "confirm_password": None,
            "username": None,
            "fullname": None,
            "verification_code": None,
            "terms_checkbox": None,
            "submit": None,
            "next_step": None
        }

        # 1. Detect Email input
        email_candidates = [
            'input[type="email"]',
            'input[name*="email" i]',
            'input[id*="email" i]',
            'input[placeholder*="email" i]',
            'input[placeholder*="邮箱" i]'
        ]
        for sel in email_candidates:
            loc = self.page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                results["email"] = sel
                break

        # 2. Detect Password inputs (Distinguish password vs confirm_password)
        pwd_locs = self.page.locator('input[type="password"]')
        pwd_count = pwd_locs.count()
        visible_pwd_indices = [
            i for i in range(pwd_count)
            if pwd_locs.nth(i).is_visible()
        ]
        if len(visible_pwd_indices) >= 2:
            results["password"] = f'input[type="password"] >> nth={visible_pwd_indices[0]}'
            results["confirm_password"] = f'input[type="password"] >> nth={visible_pwd_indices[1]}'
        elif len(visible_pwd_indices) == 1:
            results["password"] = (
                'input[type="password"]'
                if pwd_count == 1
                else f'input[type="password"] >> nth={visible_pwd_indices[0]}'
            )
        else:
            for sel in ['input[name*="password" i]', 'input[id*="password" i]', 'input[placeholder*="密码" i]']:
                loc = self.page.locator(sel)
                if loc.count() > 0 and loc.first.is_visible():
                    results["password"] = sel
                    break

        # 3. Detect Username input
        user_candidates = [
            'input[name*="username" i]',
            'input[id*="username" i]',
            'input[name*="user" i]',
            'input[placeholder*="用户名" i]',
            'input[placeholder*="username" i]'
        ]
        for sel in user_candidates:
            loc = self.page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                results["username"] = sel
                break

        # 4. Detect Fullname / Nickname input
        fullname_candidates = [
            'input[name*="fullname" i]',
            'input[name*="full_name" i]',
            'input[id*="fullname" i]',
            'input[name*="name" i]:not([name*="user" i])',
            'input[placeholder*="姓名" i]',
            'input[placeholder*="Full name" i]'
        ]
        for sel in fullname_candidates:
            loc = self.page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                results["fullname"] = sel
                break

        # 5. Detect Verification Code / OTP input
        otp_candidates = [
            'input[name*="code" i]',
            'input[name*="otp" i]',
            'input[id*="code" i]',
            'input[id*="otp" i]',
            'input[placeholder*="验证码" i]',
            'input[placeholder*="code" i]'
        ]
        for sel in otp_candidates:
            loc = self.page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                results["verification_code"] = sel
                break

        # 6. Detect Terms of Service Checkbox
        tos_candidates = [
            'input[type="checkbox"][name*="terms" i]',
            'input[type="checkbox"][name*="tos" i]',
            'input[type="checkbox"][name*="agree" i]',
            'input[type="checkbox"]'
        ]
        for sel in tos_candidates:
            loc = self.page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                results["terms_checkbox"] = sel
                break

        # 7. Detect Submit or Next-step button
        submit_candidates = [
            'button[type="submit"]',
            'input[type="submit"]',
            'button:has-text("Sign up")',
            'button:has-text("Register")',
            'button:has-text("注册")',
            'button:has-text("Create account")',
            'button:has-text("Submit")'
        ]
        for sel in submit_candidates:
            loc = self.page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                results["submit"] = sel
                break

        next_candidates = [
            'button:has-text("Next")',
            'button:has-text("下一步")',
            'button:has-text("Continue")',
            'button:has-text("继续")'
        ]
        for sel in next_candidates:
            loc = self.page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                results["next_step"] = sel
                break

        return results
