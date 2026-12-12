"""
AWS Quick (Amazon Quick Suite) Site Adapter.
Automated free-tier onboarding for https://quick.aws.com/

Registration chain (three hosts, one identity fabric):
  1. quick.aws.com            marketing landing -> "Sign up for free"
  2. us-east-1.signin.aws     email entry -> hands off to the AWS ID profile app
  3. profile.aws.amazon.com   name entry -> send-email-OTP -> 6-digit verification
  4. us-east-1.signin.aws     create AWS Builder ID password
  5. signup.aws.amazon.com    Quick free-tier service signup -> OAuth handoff
  6. quick.aws.com            authenticated workspace (hard success gate)

Why UI-first instead of pure protocol:
  Every profile/signin POST carries an AWS-issued, JS-computed ``browserData``
  fingerprint (``vs.aws.amazon.com/token``) plus a workflow state. Replaying the
  REST calls outside the browser fails AWS Trust & Safety, so the browser is kept
  as the single source of truth for state, and protocol knowledge is used only to
  *detect* API verdicts (e.g. OTP send blocked) instead of duplicating the crypto.

Mailbox choice (learned the hard way):
  Verified-pool iCloud addresses from shared suppliers are *recycled* -- one
  delivered an AWS Quick code before we ever used it, another already had a
  Builder ID. Signup therefore rotates to a fresh address when AWS reports the
  email as taken, and login polling ignores mail older than the request.

Engine note:
  Runs under both Playwright/Chrome and Camoufox (Firefox). Camoufox passes the
  Trust & Safety fingerprint checks reliably; its Playwright driver can still
  die on an uncaught AWS page error, so a run that reaches "password submitted"
  is recorded as an extract-pending asset instead of a lost account.

Anti-fake-success:
  ``True`` is returned only when quick.aws.com renders an authenticated app shell
  (marketing hero + nav removed, identity/app markers present). Landing on the
  pricing page, the waitlist, a phone gate or a payment gate raises a stage error.
"""
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.adapter import BaseSiteAdapter
from core.identity import generate_identity
from core.pilot import human_type, smart_click
from core.mail_client import MailClient, build_mail_client


class QuickSignupError(RuntimeError):
    """Stage-scoped blocker that always carries an actionable diagnostic."""

    def __init__(self, stage: str, message: str, hint: str = ""):
        self.stage = stage
        self.hint = hint
        detail = f"{message} | {hint}" if hint else message
        super().__init__(f"[{stage}] {detail}")


class AwsQuickAdapter(BaseSiteAdapter):
    """Registration adapter for Amazon Quick Suite free tier (quick.aws.com)."""

    LANDING_URL = "https://quick.aws.com/"

    NAME_INPUT = '[data-testid="signup-full-name-input"] input, input[data-testid="signup-full-name-input"]'
    EMAIL_INPUT = '[data-testid="signup-email-input"] input, input[data-testid="signup-email-input"]'
    NEXT_BUTTON = '[data-testid="signup-next-button"]'
    OTP_INPUT = (
        '[data-testid="email-verification-form-code-input"] input, '
        'input[data-testid="email-verification-form-code-input"]'
    )
    OTP_VERIFY = (
        '[data-testid="email-verification-verify-button"] button, '
        'button[data-testid="email-verification-verify-button"]'
    )
    OTP_RESEND = (
        '[data-testid="email-verification-resend-code-button"] button, '
        'button[data-testid="email-verification-resend-code-button"]'
    )
    OTP_INVALID = '[data-testid="email-verification-invalid-code-error"]'

    # AWS Trust & Safety returns this exact verdict when the OTP mailer refuses
    # to deliver (bad IP reputation / blocked mailbox domain).
    TES_BLOCKED = "Request was blocked by TES"

    # Client-side validation on the profile form: the email it holds is empty or
    # malformed, so Continue never leaves the step.
    EMAIL_INVALID_MARKERS = (
        "this email is not valid",
        "此电子邮件无效",
        "电子邮件地址无效",
        "邮箱地址无效",
    )

    def __init__(self, page, context, config=None):
        super().__init__(page, context, config)
        self.mail_client: Optional[MailClient] = None
        self._api: Dict[str, Dict[str, Any]] = {}
        self._stage = "init"
        self._console_app_attempted = False
        self._console_logged = False
        self.page.on("response", self._on_api_response)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def target_url(self) -> str:
        # Literal return value keeps `python main.py --list` introspection working.
        return "https://quick.aws.com/"

    @property
    def _mailbox_budget(self) -> int:
        """
        How many mailboxes one run may buy.

        Default is 1: a run must never silently spend more than one mailbox
        order. Raise `mail.remail.max_orders_per_run` if automatic address
        rotation on "email already registered" is worth the extra spend.
        """
        mail_cfg = (self.config.get("mail") or {}).get("remail") or {}
        try:
            budget = int(mail_cfg.get("max_orders_per_run", 1) or 1)
        except (TypeError, ValueError):
            budget = 1
        return max(1, min(budget, 5))

    def run(self) -> bool:
        """
        Allow a longer navigation budget, and rotate the mailbox when AWS rejects
        an address before any account exists.

        Recycled addresses in shared mailbox pools are already registered, which
        shows up as "the password step appeared instead of the name step". That is
        an account-level hard error for *this address only*, so buying a fresh
        mailbox is the correct response -- retrying the same address never works.
        """
        last_error: Optional[Exception] = None
        budget = self._mailbox_budget
        print(f"[*] [AWS Quick] 本次运行邮箱下单预算: {budget} 个")

        for attempt in range(1, budget + 1):
            self.safe_navigate(self.target_url(), timeout=90000)
            identity = self.prepare_identity()
            try:
                if not self.fill_form(identity):
                    return False
                return self.submit_and_confirm()
            except QuickSignupError as exc:
                last_error = exc
                reusable = exc.stage == "email_entry" and "已存在 AWS Builder ID" in str(exc)
                if not reusable or attempt >= budget:
                    if reusable:
                        print(
                            f"[!] [AWS Quick] 邮箱 {identity.get('email')} 已被占用，"
                            f"但下单预算 {budget} 已用尽，不再换号。"
                        )
                    raise
                print(
                    f"[!] [AWS Quick] 邮箱 {identity.get('email')} 已被占用，"
                    f"换新邮箱重试（第 {attempt + 1}/{budget} 个）..."
                )

        if last_error is not None:
            raise last_error
        return False

    def prepare_identity(self) -> Dict[str, Any]:
        """
        Build the identity without an address yet when a mailbox must be rented.

        The paid mailbox order is placed in `_ensure_mailbox`, only once the AWS
        email field is actually on screen: a run that dies on the landing page,
        a proxy failure or a blank render must not spend an order.
        """
        custom_email = (self.config.get("email") or "").strip()
        custom_password = (self.config.get("password") or "").strip()

        ident = generate_identity(locale="US")
        self.mail_client = None
        if custom_email:
            ident["email"] = custom_email
            if custom_password:
                ident["password"] = custom_password
        else:
            ident["email"] = ""  # rented later, at the email step

        if not ident.get("password"):
            raise QuickSignupError("identity", "密码为空，拒绝生成假账号")

        ident["site"] = "aws_quick"
        ident["stage"] = "identity_ready"
        self.account_data = ident
        return ident

    def _ensure_mailbox(self, identity: Dict[str, Any]) -> None:
        """Rent the mailbox now that the email field is visible (idempotent per attempt)."""
        if identity.get("email"):
            return
        print("[*] [AWS Quick] 已到达邮箱输入页，开始购买/领取邮箱...")
        self.mail_client = build_mail_client(self.config)
        email = (self.mail_client.create_mailbox() or "").strip()
        if not email:
            raise QuickSignupError("identity", "邮箱下单返回空地址，拒绝生成假账号")
        identity["email"] = email
        self.account_data["email"] = email

    def fill_form(self, identity: Dict[str, Any]) -> bool:
        """Landing -> sign-in handoff -> profile name (OTP is triggered here)."""
        self._set_stage("landing")
        self._dismiss_cookie_banner()
        self._open_signup()
        self._submit_email(identity)
        self._submit_name(identity)

        if self._otp_stage_visible():
            return True

        # Some risk profiles ask for the image captcha before any OTP is sent.
        if self._captcha_visible():
            self._solve_image_captcha()
            return True

        raise QuickSignupError(
            "name_submit",
            "提交姓名后未进入验证码页面",
            f"当前 URL: {self.page.url}",
        )

    def submit_and_confirm(self) -> bool:
        """Email OTP -> Builder ID password -> service signup -> workspace gate."""
        self._verify_email_otp()
        self._create_password()
        return self._reach_workspace()

    # ------------------------------------------------------------------
    # Phase 1: landing and email handoff
    # ------------------------------------------------------------------

    def _open_signup(self) -> None:
        if "signin.aws" in self.page.url or "profile.aws.amazon.com" in self.page.url:
            return

        cta = self.page.locator(
            'a:has-text("Sign up for free"), button:has-text("Sign up for free"), '
            'a:has-text("免费注册"), button:has-text("免费注册"), '
            'a:has-text("免费试用"), button:has-text("免费试用")'
        ).first
        if cta.count() == 0 or not cta.is_visible():
            cta.wait_for(state="visible", timeout=30000)

        print("[*] [AWS Quick] 点击落地页 “Sign up for free” ...")
        if not smart_click(self.page, cta):
            raise QuickSignupError("landing", "无法点击落地页注册按钮")

        self.page.wait_for_url(
            lambda url: any(
                host in url
                for host in ("signin.aws", "profile.aws.amazon.com", "signup.aws.amazon.com")
            ),
            timeout=90000,
        )
        self._dismiss_cookie_banner()

    def _submit_email(self, identity: Dict[str, Any]) -> None:
        self._set_stage("email_entry")
        email_input = self._wait_visible(
            ['input[type="email"]', self.EMAIL_INPUT], timeout=60000
        )
        if email_input is None:
            self._raise_for_known_block("email_entry")
            raise QuickSignupError(
                "email_entry",
                "未找到 AWS 邮箱输入框",
                f"当前 URL: {self.page.url}",
            )

        self._ensure_mailbox(identity)
        print(f"[*] [AWS Quick] 输入注册邮箱: {identity['email']}")
        human_type(self.page, email_input, identity["email"])
        self._dismiss_cookie_banner()

        submit = self._wait_submit_button(timeout=20000)
        if submit is None or not smart_click(self.page, submit):
            raise QuickSignupError("email_entry", "无法提交邮箱")

        # profile.aws.amazon.com mounts its own SPA; it sometimes serves an empty
        # shell, so recover a blank render before looking for fields.
        self.page.wait_for_timeout(1500)
        self._recover_blank_page("email_entry")

        landed = self._wait_visible(
            [self.NAME_INPUT, self.OTP_INPUT, 'input[type="password"]'], timeout=60000
        )
        self._raise_for_known_block("email_entry")
        if landed is not None and landed.get_attribute("type") == "password":
            raise QuickSignupError(
                "email_entry",
                "该邮箱已存在 AWS Builder ID，流程转入登录而非注册",
                "请更换一个未注册过的邮箱，或在 config.json 中清空 email 让脚本自动领号。",
            )

    def _submit_name(self, identity: Dict[str, Any]) -> None:
        """Fill the profile display name; this call triggers /api/send-otp."""
        if self._otp_stage_visible():
            return

        self._set_stage("profile_name")
        name_input = self._wait_visible([self.NAME_INPUT], timeout=45000)
        if name_input is None and not self._recover_blank_page("profile_name"):
            raise QuickSignupError(
                "profile_name",
                "姓名页持续白屏（profile.aws.amazon.com 未渲染）",
                f"当前 URL: {self.page.url} | 已重载 3 次仍无内容，属站点侧渲染失败。",
            )
        if name_input is None:
            # The email step may appear again on the profile host.
            email_input = self._wait_visible([self.EMAIL_INPUT, 'input[type="email"]'], timeout=10000)
            if email_input is not None:
                self._ensure_mailbox(identity)
                human_type(self.page, email_input, identity["email"])
                submit = self._wait_submit_button(timeout=15000)
                if submit is not None:
                    smart_click(self.page, submit)
                name_input = self._wait_visible([self.NAME_INPUT], timeout=45000)

        if name_input is None:
            self._raise_for_known_block("profile_name")
            raise QuickSignupError(
                "profile_name",
                "未找到姓名输入框",
                f"当前 URL: {self.page.url}",
            )

        # `#/signup/enter-email` has two variants on the profile host: the summary
        # (email shown as text + "Change") and an editable form (Email + Name).
        # The editable one renders with an empty email, so submitting the name
        # alone fails validation with "This email is not valid".
        email_field = self._wait_visible([self.EMAIL_INPUT, 'input[type="email"]'], timeout=1500)
        if email_field is not None:
            try:
                current = (email_field.input_value() or "").strip()
            except Exception:
                current = ""
            if current != identity["email"]:
                print(f"[*] [AWS Quick] 姓名页邮箱为空，补填: {identity['email']}")
                human_type(self.page, email_field, identity["email"])

        print(f"[*] [AWS Quick] 填写显示姓名: {identity['full_name']}")
        human_type(self.page, name_input, identity["full_name"])

        submit = self._wait_visible([self.NEXT_BUTTON], timeout=20000) or self._wait_submit_button(timeout=5000)
        if submit is None or not smart_click(self.page, submit):
            raise QuickSignupError("profile_name", "无法提交姓名")

        self._await_otp_dispatch()

    def _otp_verdict(self) -> str:
        """non-raising OTP dispatch verdict: dispatched|blocked|captcha|pending."""
        if self._otp_stage_visible():
            return "dispatched"
        if self._captcha_visible():
            return "captcha"
        verdict = self._api.get("/api/send-otp")
        if verdict and verdict.get("status", 200) >= 400:
            return "blocked"
        low = self._page_text().lower()
        if "not eligible for signup" in low or "err-837" in low or "blocked by tes" in low:
            return "blocked"
        return "pending"

    def _wait_otp_verdict(self, timeout: int) -> str:
        deadline = time.time() + timeout
        while time.time() < deadline:
            verdict = self._otp_verdict()
            if verdict != "pending":
                return verdict
            self.page.wait_for_timeout(400)
        return "pending"

    def _await_otp_dispatch(self) -> None:
        """Wait for /api/send-otp; cool down and retry when TES blocks the send."""
        for attempt in range(1, 4):
            if self._email_field_invalid():
                raise QuickSignupError(
                    "profile_name",
                    "profile 页邮箱校验未通过（This email is not valid）",
                    f"当前 URL: {self.page.url} | 邮箱未被表单接受，验证码从未发出。",
                )
            verdict = self._wait_otp_verdict(40)
            if verdict == "dispatched":
                self._set_stage("otp_dispatched")
                print("[*] [AWS Quick] 验证码邮件已获准下发，进入收码环节。")
                return
            if verdict == "captcha":
                self._solve_image_captcha()
                return
            if verdict == "blocked" and attempt < 3:
                wait = 15 * attempt
                print(
                    f"[!] [AWS Quick] send-otp 被 TES 拦截，冷却 {wait}s 后重试 "
                    f"({attempt}/2)..."
                )
                time.sleep(wait)
                self._api.pop("/api/send-otp", None)
                btn = self._wait_visible([self.NEXT_BUTTON], timeout=5000) or self._wait_submit_button(5000)
                if btn is None or not smart_click(self.page, btn):
                    break
                continue
            break

        self._raise_for_known_block("otp_send")
        raise QuickSignupError(
            "otp_send",
            "AWS 验证码下发失败（已按退避策略重试）",
            f"当前 URL: {self.page.url} | 页面片段: {self._short_text()}",
        )

    # ------------------------------------------------------------------
    # Phase 2: OTP and password
    # ------------------------------------------------------------------

    def _verify_email_otp(self) -> None:
        self._set_stage("otp_verification")
        otp_input = self._wait_visible([self.OTP_INPUT], timeout=45000)
        if otp_input is None:
            self._raise_for_known_block("otp_verification")
            raise QuickSignupError(
                "otp_verification",
                "未找到验证码输入框",
                f"当前 URL: {self.page.url}",
            )

        code = self._acquire_otp_code(timeout_secs=120, raise_on_timeout=False)
        if not code:
            print("[!] [AWS Quick] 120 秒未收到验证码，点击 Resend code 并继续等待 ...")
            self._resend_otp()
            code = self._acquire_otp_code(timeout_secs=180, raise_on_timeout=False)
        if not code:
            raise QuickSignupError(
                "otp_wait",
                "300 秒内仍未收到验证码（已重发一次）",
                "检查 Remail 订单状态与收信窗口；iCloud purchase 模式通常更稳定。",
            )
        print(f"[*] [AWS Quick] 填入邮箱验证码: {code}")
        human_type(self.page, otp_input, code)

        verify_btn = self._wait_visible([self.OTP_VERIFY], timeout=15000)
        if verify_btn is None or not smart_click(self.page, verify_btn):
            raise QuickSignupError("otp_verification", "无法提交验证码")

        outcome = self._wait_otp_outcome(timeout=60)
        if outcome == "captcha":
            self._solve_image_captcha()
            outcome = self._wait_otp_outcome(timeout=60)
        if outcome == "security_check":
            self._solve_security_challenge("after_otp")
            outcome = self._wait_otp_outcome(timeout=60)
        if outcome == "invalid":
            print("[!] [AWS Quick] 验证码被拒，重发一次...")
            self._resend_otp()
            code = self._acquire_otp_code(timeout_secs=180)
            human_type(self.page, otp_input, code)
            verify_btn = self._wait_visible([self.OTP_VERIFY], timeout=15000)
            if verify_btn is not None:
                smart_click(self.page, verify_btn)
            outcome = self._wait_otp_outcome(timeout=60)
            if outcome == "captcha":
                self._solve_image_captcha()
                outcome = self._wait_otp_outcome(timeout=60)
            if outcome == "security_check":
                self._solve_security_challenge("after_otp_retry")
                outcome = self._wait_otp_outcome(timeout=60)

        if outcome != "password":
            self._raise_for_known_block("otp_verification")
            raise QuickSignupError(
                "otp_verification",
                "邮箱验证码未能通过",
                f"当前 URL: {self.page.url} | 页面片段: {self._short_text()}",
            )

        print("[+] [AWS Quick] 邮箱验证通过，进入 Builder ID 密码创建。")

    def _security_challenge_visible(self) -> bool:
        low = self._page_text().lower()
        if any(k in low for k in ("security check", "please click verify", "安全验证", "点击验证")):
            return True
        if "验证码无效" in low:
            btn = self.page.locator('button:has-text("Verify"), button:has-text("验证")').first
            try:
                return btn.count() > 0 and btn.is_visible()
            except Exception:
                return False
        return False

    def _solve_security_challenge(self, stage: str) -> bool:
        """AWS WAF \"Security check\": a human clicks Verify and solves the challenge."""
        if not self._security_challenge_visible():
            return True
        if bool(self.config.get("browser", {}).get("headless", False)):
            raise QuickSignupError(
                "security_check",
                "AWS 触发 WAF Security check，无头环境无法静默通过",
                "将 config.browser.headless 置为 false 后重跑，脚本会等待人工完成 Verify。",
            )

        self._set_stage(f"security_check:{stage}")
        print("\n" + "=" * 66)
        print("  [AWS Quick] 出现 AWS Security check（WAF 人机验证）")
        print("  请在 Chrome 窗口点击 Verify，并按提示完成验证；脚本最多等待 240 秒。")
        print("=" * 66 + "\n")

        deadline = time.time() + 240
        last_click = 0.0
        while time.time() < deadline:
            if not self._security_challenge_visible():
                print("[+] [AWS Quick] Security check 已通过。")
                return True
            low = self._page_text().lower()
            if time.time() - last_click > 30 and (
                "please click verify" in low or "点击验证" in low or last_click == 0
            ):
                for label in ("Verify", "验证"):
                    btn = self.page.locator(f'button:has-text("{label}")').first
                    try:
                        if btn.count() > 0 and btn.is_visible():
                            btn.click(timeout=3000)
                            last_click = time.time()
                            break
                    except Exception:
                        continue
            self.page.wait_for_timeout(1000)

        raise QuickSignupError(
            "security_check",
            "AWS Security check 在 240 秒内未通过",
            "请确认已在弹出窗口中完成人机验证后重跑。",
        )

    def _create_password(self) -> None:
        self._set_stage("password_creation")
        fields = self._visible_password_fields(timeout=60000)
        if not fields:
            self._raise_for_known_block("password_creation")
            raise QuickSignupError(
                "password_creation",
                "未找到密码输入框",
                f"当前 URL: {self.page.url}",
            )

        if len(fields) < 2:
            # The confirm field can mount a beat later than the first one.
            extra = self._visible_password_fields(timeout=5000)
            if len(extra) > len(fields):
                fields = extra

        print("[*] [AWS Quick] 设置 AWS Builder ID 登录密码 ...")
        password = self.account_data["password"]
        # CloudScape mounts the confirm field only after the first field has a value,
        # and re-renders on input. Re-query and refill until every password input
        # (including the late-mounted confirm box) holds the same value.
        for attempt in range(6):
            for field in self._visible_password_fields(timeout=2000):
                try:
                    if field.input_value() != password:
                        field.click()
                        field.fill(password)
                except Exception:
                    continue
            raw = self.page.locator('input[type="password"]')
            values = []
            for i in range(raw.count()):
                try:
                    values.append(raw.nth(i).input_value())
                except Exception:
                    values.append("")
            print(f"    -> password inputs: {[len(v) for v in values]} (attempt {attempt + 1})")
            if len(values) >= 2 and all(v == password for v in values):
                break
            self.page.wait_for_timeout(500)

        if len(values) < 2 or not all(v == password for v in values):
            raise QuickSignupError(
                "password_creation",
                "密码/确认密码输入框未能同时写入一致的值",
                f"输入框长度: {[len(v) for v in values]}",
            )

        # Builder ID may require an explicit agreement checkbox on this page.
        self._check_terms_checkbox()

        self._solve_security_challenge("before_password_submit")

        clicked = False
        for label in (
            "Create AWS Builder ID",
            "Set new password",
            "Create password",
            "Set password",
            "Continue",
        ):
            btn = self.page.locator(f'button:has-text("{label}")').first
            if btn.count() > 0 and btn.is_visible():
                clicked = smart_click(self.page, btn)
                if clicked:
                    break
        if not clicked:
            submit = self._wait_submit_button(timeout=10000)
            if submit is not None:
                clicked = smart_click(self.page, submit)
        if not clicked:
            raise QuickSignupError("password_creation", "未找到提交密码的按钮")

        self.page.wait_for_timeout(4000)
        if self._security_challenge_visible():
            self._solve_security_challenge("after_password_submit")
            submit = self._wait_submit_button(timeout=10000)
            if submit is not None:
                smart_click(self.page, submit)
            self.page.wait_for_timeout(5000)
        self._raise_for_known_block("password_creation")
        self._set_stage("password_submitted")

    def _wait_otp_outcome(self, timeout: int = 60) -> str:
        """Return one of: password | invalid | captcha | pending."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._captcha_visible():
                return "captcha"
            if self._security_challenge_visible():
                return "security_check"
            invalid = self.page.locator(self.OTP_INVALID).first
            if invalid.count() > 0 and invalid.is_visible():
                return "invalid"
            if self._visible_password_fields(timeout=200):
                return "password"
            self._raise_for_known_block("otp_verification")
            self.page.wait_for_timeout(500)
        return "pending"

    def _resend_otp(self) -> None:
        btn = self.page.locator(self.OTP_RESEND).first
        if btn.count() > 0 and btn.is_visible():
            smart_click(self.page, btn)
            self.page.wait_for_timeout(1500)

    # ------------------------------------------------------------------
    # Phase 3: service signup -> authenticated workspace
    # ------------------------------------------------------------------

    def _reach_workspace(self) -> bool:
        self._set_stage("service_signup")
        deadline = time.time() + 180
        handled_contact = False

        while time.time() < deadline:
            url = self.page.url
            text = self._page_text()
            low = text.lower()

            # OAuth consent screens can appear between Builder ID and Quick.
            if self._click_consent_if_present(url, low):
                self.page.wait_for_timeout(2000)
                continue

            if "quick.aws.com" in url and self._looks_like_workspace(text):
                return self._confirm_workspace(url, text)

            if "account.global.app.aws" in url:
                followed = self._handle_account_console(url, text)
                if not followed and not self._console_app_attempted:
                    # Keep the account console alive; probe the app in a new tab.
                    self._console_app_attempted = True
                    probe = self.page.context.new_page()
                    try:
                        probe.goto(
                            "https://quick.aws.com/sn/start",
                            wait_until="domcontentloaded",
                            timeout=60000,
                        )
                        probe.wait_for_timeout(5000)
                        probe_text = probe.evaluate(
                            "() => document.body ? document.body.innerText : ''"
                        ) or ""
                        print(f"[*] [AWS Quick] 新标签探测工作区: {probe.url}")
                        if "quick.aws.com" in probe.url and self._looks_like_workspace(probe_text):
                            try:
                                probe.close()
                            except Exception:
                                pass
                            return self._confirm_workspace(probe.url, probe_text)
                        probe.close()
                    except Exception as exc:
                        print(f"[!] [AWS Quick] 新标签探测失败: {exc}")
                        try:
                            probe.close()
                        except Exception:
                            pass

            if "signup.aws.amazon.com" in url:
                self._guard_payment_and_phone(low)
                if not handled_contact and self._looks_like_contact_page(low):
                    handled_contact = True
                    self._fill_aws_contact_info()
                    continue

            if any(
                k in low
                for k in (
                    "waitlist",
                    "not available in your region",
                    "not available in your country",
                    "等待名单",
                    "等候名单",
                    "在您所在的国家",
                    "在您所在的地区",
                )
            ):
                raise QuickSignupError(
                    "service_signup",
                    "Quick 未对当前邮箱/地区放行（等待名单或地区限制）",
                    "发信成功不等于准入，请更换地区/IP 或邮箱域名后重试。",
                )

            self.page.wait_for_timeout(1000)

        self._raise_for_known_block("service_signup")
        raise QuickSignupError(
            "service_signup",
            "180 秒内未进入 Quick 工作区",
            f"当前 URL: {self.page.url} | 页面片段: {self._short_text()}",
        )

    def _confirm_workspace(self, url: str, text: str) -> bool:
        """Hard evidence gate: identity or app shell must be visible."""
        low = text.lower()
        email = str(self.account_data.get("email", "")).lower()
        first_name = str(self.account_data.get("first_name", "")).lower()

        evidence: List[str] = []
        if email and email in low:
            evidence.append("account_email_visible")
        if first_name and re.search(rf"\b{re.escape(first_name)}\b", low):
            evidence.append("first_name_visible")
        markers = ("new chat", "workspace", "spaces", "agents", "connectors", "your feed", "ask quick")
        hits = [m for m in markers if m in low]
        if len(hits) >= 2:
            evidence.append("app_shell:" + ",".join(hits[:3]))

        if not evidence:
            raise QuickSignupError(
                "workspace_assert",
                "已回到 quick.aws.com，但未检测到登录态证据（疑似营销页/Waitlist）",
                f"URL: {url} | 页面片段: {self._short_text()}",
            )

        self.account_data.update({
            "final_url": url,
            "signup_status": "workspace_reached",
            "login_evidence": ";".join(evidence),
            "stage": "completed",
        })
        print("[+] [AWS Quick] 二次校验通过，已进入 Quick 工作区。")
        print(f"[+] [AWS Quick] URL: {url}")
        print(f"[+] [AWS Quick] 证据: {', '.join(evidence)}")
        return True

    def _handle_account_console(self, url: str, text: str) -> bool:
        """
        account.global.app.aws is the Quick account console reached right after
        Builder ID creation. It is NOT the workspace: a brand-new account can be
        instantly suspended, and that must never be reported as success.
        """
        low = text.lower()
        match = re.search(r"/settings/(\d+)/", url)
        if match:
            self.account_data["aws_account_id"] = match.group(1)

        if not self._console_logged:
            self._console_logged = True
            print(f"[*] [AWS Quick] 控制台文本: {re.sub(r'\s+', ' ', text)[:900]}")
            try:
                controls = self.page.evaluate(
                    """() => Array.from(document.querySelectorAll('button,a'))
                        .filter(e => e.offsetParent !== null)
                        .map(e => ((e.innerText || e.getAttribute('aria-label') || '').trim()))
                        .filter(Boolean).slice(0, 40)"""
                )
                print(f"[*] [AWS Quick] 控制台可见控件: {controls}")
            except Exception:
                pass
            out_dir = Path(self.config.get("output_dir", "./results")) / "snapshots"
            out_dir.mkdir(parents=True, exist_ok=True)
            try:
                self.page.screenshot(
                    path=str(out_dir / f"aws_quick_console_{int(time.time())}.png"),
                    full_page=True,
                )
            except Exception:
                pass

        if any(k in text for k in ("账号已暂停", "账户已暂停", "已停用")) or "account is suspended" in low:
            self.account_data["stage"] = "account_suspended"
            raise QuickSignupError(
                "account_suspended",
                "Quick 账号已创建，但被 AWS 判定为 suspended（暂停）",
                "账号凭据已随失败台账落盘。常见原因是出口 IP 地区/邮箱域名风险，"
                "或免费层仍需支付方式激活；请换用目标国住宅 IP 与自备邮箱重试。",
            )

        # Active console: follow an explicit "open Quick" entry point if present.
        for label in (
            "Open Quick",
            "Go to Quick",
            "Launch Quick",
            "Get started",
            "Start now",
            "Set up Quick",
            "打开 Quick",
            "转到 Quick",
            "开始使用",
            "设置 Quick",
        ):
            btn = self.page.locator(f'a:has-text("{label}"), button:has-text("{label}")').first
            try:
                if btn.count() > 0 and btn.is_visible():
                    print(f"[*] [AWS Quick] 从控制台进入工作区: {label}")
                    smart_click(self.page, btn)
                    return True
            except Exception:
                continue
        return False

    def _click_consent_if_present(self, url: str, low: str) -> bool:
        if not any(k in url for k in ("consent", "authorize", "oauth")) and "requesting access" not in low:
            return False
        btn = self.page.locator(
            'button:has-text("Allow"), button:has-text("Authorize"), '
            'button:has-text("允许"), button:has-text("授权")'
        ).first
        if btn.count() == 0 or not btn.is_visible():
            btn = self._wait_submit_button(timeout=3000)
        if btn is not None and btn.count() > 0 and btn.is_visible():
            print("[*] [AWS Quick] 确认 OAuth 授权 ...")
            return bool(smart_click(self.page, btn))
        return False

    def _guard_payment_and_phone(self, low: str) -> None:
        if any(
            k in low
            for k in (
                "payment method",
                "credit card",
                "debit card",
                "billing information",
                "付款方式",
                "信用卡",
                "借记卡",
                "账单信息",
            )
        ):
            raise QuickSignupError(
                "payment_gate",
                "AWS 服务注册要求绑定支付方式（信用卡/借记卡）",
                "当前账号已创建到 Builder ID，但 Quick 免费层仍触发了 AWS 付费账户门槛；需在该节点人工接管。",
            )
        if any(
            k in low
            for k in (
                "verify your phone",
                "phone verification",
                "one-time password sent",
                "sent an sms",
                "验证您的手机",
                "手机验证",
                "短信验证码",
            )
        ):
            raise QuickSignupError(
                "phone_gate",
                "AWS 要求手机短信验证，当前无 SMS 接码通道",
                "请配置短信接码服务后重跑，或在该节点人工接管。",
            )

    # ------------------------------------------------------------------
    # AWS signup contact form (best-effort, guarded)
    # ------------------------------------------------------------------

    @staticmethod
    def _looks_like_contact_page(low: str) -> bool:
        return any(
            k in low
            for k in (
                "contact information",
                "your contact information",
                "add your contact",
                "business information",
                "联系信息",
                "公司信息",
            )
        )

    def _fill_aws_contact_info(self) -> None:
        print("[*] [AWS Quick] 检测到 AWS 联系信息页，尝试填写已有身份字段 ...")
        ident = self.account_data
        self._select_country()
        self._fill_by_names(
            [
                ('input[name="fullName"]', ident.get("full_name", "")),
                ('input[name="addressLine1"]', "1200 Market Street"),
                ('input[name="city"]', ident.get("city", "")),
                ('input[name="stateOrRegion"]', ident.get("state", "")),
                ('input[name="state"]', ident.get("state", "")),
                ('input[name="postalCode"]', ident.get("postal_code", "")),
                ('input[name="phoneNumber"]', ident.get("phone", "")),
                ('input[name="phone"]', ident.get("phone", "")),
            ]
        )
        self._check_terms_checkbox()
        for label in ("Continue", "Next", "Create account", "Submit"):
            btn = self.page.locator(f'button:has-text("{label}")').first
            if btn.count() > 0 and btn.is_visible():
                smart_click(self.page, btn)
                break
        self.page.wait_for_timeout(3000)

    def _select_country(self) -> None:
        country = (self.config.get("defaults", {}) or {}).get("country", "US")
        select = self.page.locator('select[name="country"], select[id*="country" i]').first
        if select.count() == 0 or not select.is_visible():
            return
        for opt in ("United States", country, "United States of America"):
            try:
                select.select_option(label=opt)
                return
            except Exception:
                continue
        try:
            select.select_option(value=country)
        except Exception:
            pass

    def _fill_by_names(self, pairs) -> None:
        for selector, value in pairs:
            if not value:
                continue
            loc = self.page.locator(selector).first
            try:
                if loc.count() > 0 and loc.is_visible() and not loc.input_value():
                    human_type(self.page, loc, str(value))
            except Exception:
                continue

    # ------------------------------------------------------------------
    # Captcha / verification helpers
    # ------------------------------------------------------------------

    def _solve_image_captcha(self) -> None:
        """AWS image captcha has no silent path; hand the frame to a human."""
        self._set_stage("captcha")
        shot = self._capture_captcha()
        headless = bool(self.config.get("browser", {}).get("headless", False))
        if headless:
            raise QuickSignupError(
                "captcha",
                "AWS 触发图片字符验证码，无头环境无法静默通过",
                f"验证码截图: {shot} | 将 config.browser.headless 置为 false 后重跑，脚本会暂停等待人工输入。",
            )

        print("\n" + "=" * 66)
        print("  [AWS Quick] 出现图片字符验证码，请在截图中查看字符：")
        print(f"  {shot}")
        print("=" * 66)

        for _ in range(3):
            try:
                guess = input("[?] 请输入验证码字符（回车提交）: ").strip()
            except Exception:
                guess = ""
            if not guess:
                raise QuickSignupError("captcha", "未输入图片验证码字符")
            field = self._wait_visible(['form input[type="text"]', 'input[name*="captcha" i]', 'input[type="text"]'], timeout=5000)
            if field is None:
                raise QuickSignupError("captcha", "未找到验证码输入框", f"截图: {shot}")
            human_type(self.page, field, guess)
            for label in ("I'm not a robot", "Submit", "Continue", "Verify"):
                btn = self.page.locator(f'button:has-text("{label}")').first
                if btn.count() > 0 and btn.is_visible():
                    smart_click(self.page, btn)
                    break
            self.page.wait_for_timeout(3000)
            if not self._captcha_visible():
                print("[+] [AWS Quick] 图片验证码已通过。")
                return
            shot = self._capture_captcha()

        raise QuickSignupError("captcha", "图片验证码连续 3 次未通过", f"截图: {shot}")

    def _capture_captcha(self) -> Path:
        out_dir = Path(self.config.get("output_dir", "./results")) / "snapshots"
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"aws_quick_captcha_{int(time.time())}.png"
        try:
            self.page.screenshot(path=str(path), full_page=True)
        except Exception as exc:
            return Path(f"截图失败: {exc}")
        return path

    def _captcha_visible(self) -> bool:
        text = self._page_text().lower()
        return (
            "are you a robot" in text
            or "机器人" in text
            or "/signup/captcha" in self.page.url
        )

    # ------------------------------------------------------------------
    # OTP mailbox
    # ------------------------------------------------------------------

    def _acquire_otp_code(self, timeout_secs: int = 240, raise_on_timeout: bool = True):
        if self.mail_client:
            print(f"[*] [AWS Quick] 轮询 {self.mail_client.provider} 邮箱获取 6 位验证码（最长 {timeout_secs}s）...")
            code = self.mail_client.poll_for_verification_code(
                timeout_secs=timeout_secs, pattern=r"\b\d{6}\b"
            )
            if not code:
                if not raise_on_timeout:
                    return None
                raise QuickSignupError(
                    "otp_wait",
                    f"{timeout_secs} 秒内未收到 AWS 验证码邮件",
                    "优先使用 iCloud/Gmail 等可信邮箱，并确认 Remail 订单仍在收信窗口内。",
                )
            return code

        print("\n" + "=" * 66)
        print(f"  [AWS Quick] 验证码已发送至: {self.account_data.get('email')}")
        print("  请查收邮件并粘贴 6 位验证码。")
        print("=" * 66 + "\n")
        code = input("[?] 请输入 6 位验证码: ").strip()
        if not re.fullmatch(r"\d{6}", code):
            raise QuickSignupError("otp_wait", "输入的不是 6 位数字验证码")
        return code

    # ------------------------------------------------------------------
    # API verdicts / block detection
    # ------------------------------------------------------------------

    def _on_api_response(self, response) -> None:
        for key in ("/api/send-otp", "/api/start", "/api/create-identity", "/api/verify-captcha"):
            if key not in response.url:
                continue
            info: Dict[str, Any] = {"status": response.status}
            try:
                info["body"] = response.json()
            except Exception:
                try:
                    info["body"] = {"raw": response.text()[:300]}
                except Exception:
                    info["body"] = {}
            self._api[key] = info

    def _raise_for_known_block(self, stage: str) -> None:
        low = self._page_text().lower()
        if "not eligible for signup" in low:
            raise QuickSignupError(
                stage,
                "该邮箱域名不被 AWS 接受（This email is not eligible for signup）",
                "请更换邮箱域名（自备 Gmail/Outlook）后重试。",
            )

        otp = self._api.get("/api/send-otp")
        if otp and otp.get("status", 200) >= 400:
            body = otp.get("body") or {}
            code = str(body.get("errorCode", ""))
            message = str(body.get("message", ""))
            if code == "BLOCKED" or self.TES_BLOCKED in message:
                raise QuickSignupError(
                    stage,
                    f"AWS 拒绝下发验证码：{message or code}（Trust & Safety / TES 拦截）",
                    "当前出口 IP 或邮箱域名被 AWS 判定为高风险。请在 config.json 的 browser.proxy "
                    "配置目标国住宅代理，并优先使用自备邮箱重试。",
                )
            raise QuickSignupError(
                stage,
                f"AWS 验证码接口返回 {otp.get('status')}：{code} {message}".strip(),
                "更换出口 IP / 邮箱域名后重试。",
            )

        if "err-837" in low or "error processing your request" in low:
            raise QuickSignupError(
                stage,
                "AWS 注册流程返回 ERR-837 通用错误",
                "通常仍是 Trust & Safety 风控：更换干净住宅 IP 与邮箱后重试。",
            )

    # ------------------------------------------------------------------
    # Small DOM helpers (conditional waits, no blind sleeps)
    # ------------------------------------------------------------------

    def _set_stage(self, stage: str) -> None:
        self._stage = stage
        self.account_data["stage"] = stage
        print(f"[*] [AWS Quick] stage: {stage}")

    def _page_text(self) -> str:
        try:
            return self.page.evaluate("() => document.body ? document.body.innerText : ''") or ""
        except Exception:
            return ""

    def _short_text(self) -> str:
        return re.sub(r"\s+", " ", self._page_text())[:260]

    def _wait_visible(self, selectors: List[str], timeout: int = 20000):
        deadline = time.time() + timeout / 1000.0
        while time.time() < deadline:
            for selector in selectors:
                loc = self.page.locator(selector).first
                try:
                    if loc.count() > 0 and loc.is_visible():
                        return loc
                except Exception:
                    continue
            self.page.wait_for_timeout(250)
        return None

    def _recover_blank_page(self, stage: str) -> bool:
        """
        profile.aws.amazon.com occasionally serves an empty SPA shell: the URL is
        on `#/signup/start` but nothing renders (observed as a fully white page).
        A reload usually mounts the app, so retry that before declaring failure.
        """
        for attempt in range(1, 4):
            blank = len(self._page_text().strip()) < 40
            if not blank:
                return True
            print(f"[!] [AWS Quick] {stage} 页面空白（{attempt}/3），重载重试 ...")
            try:
                self.page.reload(wait_until="domcontentloaded", timeout=60000)
            except Exception as exc:
                print(f"[!] [AWS Quick] reload 失败: {exc}")
            self.page.wait_for_timeout(2500)
        return len(self._page_text().strip()) >= 40

    def _email_field_invalid(self) -> bool:
        """Whether the profile form rejected the email it was given."""
        low = self._page_text().lower()
        return any(marker in low for marker in self.EMAIL_INVALID_MARKERS)

    def _wait_submit_button(self, timeout: int = 15000):
        """Language-independent submit lookup (AWS localizes button labels)."""
        deadline = time.time() + timeout / 1000.0
        while time.time() < deadline:
            # Explicit AWS test ids first: the cookie banner's Accept/Decline are
            # also `button[type=submit]` and would otherwise win by DOM order.
            for selector in (self.NEXT_BUTTON, '[data-testid="test-primary-button"]'):
                loc = self.page.locator(selector).first
                try:
                    if loc.count() > 0 and loc.is_visible():
                        return loc
                except Exception:
                    continue
            buttons = self.page.locator('button[type="submit"], input[type="submit"]')
            for i in range(buttons.count()):
                btn = buttons.nth(i)
                try:
                    if btn.is_visible():
                        return btn
                except Exception:
                    continue
            self.page.wait_for_timeout(250)
        return None

    def _otp_stage_visible(self) -> bool:
        loc = self.page.locator(self.OTP_INPUT).first
        try:
            return loc.count() > 0 and loc.is_visible()
        except Exception:
            return False

    def _visible_password_fields(self, timeout: int = 5000) -> List[Any]:
        deadline = time.time() + timeout / 1000.0
        while time.time() < deadline:
            fields = []
            loc = self.page.locator('input[type="password"]')
            for i in range(loc.count()):
                item = loc.nth(i)
                try:
                    if item.is_visible():
                        fields.append(item)
                except Exception:
                    continue
            if fields:
                return fields
            self.page.wait_for_timeout(250)
        return []

    def _check_terms_checkbox(self) -> None:
        low = self._page_text().lower()
        if not any(k in low for k in ("agree", "terms", "conditions")):
            return
        for selector in (
            'input[type="checkbox"][name*="terms" i]',
            'input[type="checkbox"][id*="terms" i]',
            'input[type="checkbox"][name*="agree" i]',
            'input[type="checkbox"][id*="agree" i]',
        ):
            loc = self.page.locator(selector).first
            try:
                if loc.count() > 0 and loc.is_visible() and not loc.is_checked():
                    loc.check(force=True)
                    return
            except Exception:
                continue

    def _dismiss_cookie_banner(self) -> None:
        for label in ("Decline", "Accept all cookies", "Accept", "拒绝", "接受所有 Cookie"):
            btn = self.page.locator(f'button:has-text("{label}")').first
            try:
                if btn.count() > 0 and btn.is_visible():
                    btn.click(timeout=3000)
                    self.page.wait_for_timeout(250)
                    return
            except Exception:
                continue

    # ------------------------------------------------------------------
    # Workspace assertion
    # ------------------------------------------------------------------

    @staticmethod
    def _looks_like_workspace(text: str) -> bool:
        low = text.lower()
        if "the ai built only for work" in low:
            return False
        if "release notes" in low and "case studies" in low:
            return False
        if len(low) < 200:
            return False
        return True
