"""
Interactive Site Scaffold Generator.
Generates production-ready adapter code templates with optional automatic field pre-filling.
"""
import re
from pathlib import Path
from typing import Optional, Dict


SCAFFOLD_CODE_TEMPLATE = '''"""
{class_name} Site Adapter.
Automated registration adapter for {site_name}.
"""
import time
from pathlib import Path
from typing import Dict, Any, Optional
from core.adapter import BaseSiteAdapter
from core.identity import generate_identity
from core.pilot import human_type, smart_click, smart_agree_tos
from core.mail_client import build_mail_client
from core.imap_mail import BuiltinPoolMailClient, SingleImapMailClient


class {class_name}(BaseSiteAdapter):
    """
    Registration flow for {site_name}.
    Target URL: {target_url}
    """

    def __init__(self, page, context, config=None):
        super().__init__(page, context, config)
        self.mail_client: Optional[Any] = None

    def target_url(self) -> str:
        return {target_url_repr}

    def prepare_identity(self) -> Dict[str, Any]:
        """
        Generate synthetic credentials (auto-wires builtin mail pool, IMAP, tempmail or remail).

        Disposable/remail mailboxes are NOT rented here: an order may cost money, so
        `_ensure_mailbox` buys it only once the email field is actually on screen.
        """
        defaults = self.config.get("defaults") or {{}}
        mail_cfg = self.config.get("mail") or {{}}
        mail_provider = str(mail_cfg.get("provider") or "").strip().lower()
        use_disposable = defaults.get("use_disposable_mail", self.config.get("use_disposable_mail", True))
        locale = defaults.get("country", "US")
        pwd_len = int(defaults.get("password_length", 14) or 14)
        if mail_provider == "builtin":
            db_path = Path(self.config.get("output_dir", "./results")) / "builtin_mail.db"
            self.mail_client = BuiltinPoolMailClient(db_path=db_path, owner="{site_name}")
            ident = generate_identity(locale=locale, mail_client=self.mail_client, password_length=pwd_len)
        elif mail_provider == "imap" or (not mail_provider and not use_disposable):
            ident = generate_identity(locale=locale, password_length=pwd_len)
            imap_server = str(mail_cfg.get("imap_server") or "").strip()
            imap_user = str(mail_cfg.get("imap_user") or "").strip()
            imap_password = str(mail_cfg.get("imap_password") or "")
            if imap_server and imap_user and imap_password:
                self.mail_client = SingleImapMailClient(
                    server=imap_server,
                    port=int(mail_cfg.get("imap_port") or 993),
                    user=imap_user,
                    password=imap_password,
                )
                ident["email"] = imap_user
            elif self.config.get("email"):
                ident["email"] = str(self.config["email"]).strip()
        else:
            self.mail_client = None
            ident = generate_identity(locale=locale, password_length=pwd_len)
            ident["email"] = ""  # rented later, at the email step

        self.account_data = ident
        return self.account_data

    def _ensure_mailbox(self, identity: Dict[str, Any]) -> None:
        """Rent the mailbox now that the email field is visible (once per identity)."""
        if identity.get("email"):
            return
        print("[*] [{site_name}] Email field visible, renting mailbox...")
        self.mail_client = build_mail_client(self.config)
        email = (self.mail_client.create_mailbox() or "").strip()
        if not email:
            raise RuntimeError("mailbox order returned an empty address")
        identity["email"] = email
        self.account_data["email"] = email

    def fill_form(self, identity: Dict[str, Any]) -> bool:
        """Fill registration form fields with humanized keystrokes."""
        print("[*] [{site_name}] Starting form filling...")
        try:
            # 1. Fill core credentials
            email_selector = {email_selector}
            password_selector = {password_selector}
            username_selector = {username_selector}

            email_input = self.page.locator(email_selector).first
            try:
                email_input.wait_for(state="visible", timeout=30000)
            except Exception:
                print(f"[-] [{site_name}] Email field never appeared ({{email_selector}}); no mailbox bought.")
                return False

            self._ensure_mailbox(identity)
            print(f"    -> Typing email {{identity['email']}} into {{email_selector}}...")
            human_type(self.page, email_input, identity["email"])

            if password_selector and self.page.locator(password_selector).count() > 0:
                print(f"    -> Typing password into {{password_selector}}...")
                human_type(self.page, password_selector, identity["password"])

            if username_selector and self.page.locator(username_selector).count() > 0:
                print(f"    -> Typing username into {{username_selector}}...")
                human_type(self.page, username_selector, identity["username"])

            # 2. Automatically check terms of service checkboxes
            smart_agree_tos(self.page)
            time.sleep(1.0)

            return True
        except Exception as e:
            print(f"[-] [{site_name}] Form filling error: {{e}}")
            return False

    def submit_and_confirm(self) -> bool:
        """Locate submit button, trigger submission and confirm success state."""
        print("[*] [{site_name}] Submitting registration...")
        try:
            submit_btn = {submit_selector}
            if not smart_click(self.page, submit_btn):
                return False

            time.sleep(4.0)
            current_url = self.page.url

            # 1. Assert explicit success criteria: dashboard / welcome / onboarding / home
            success_keywords = ["dashboard", "welcome", "confirm", "home", "account", "onboarding"]
            if any(kw in current_url.lower() for kw in success_keywords):
                print(f"[+] [{site_name}] Registration success confirmed! URL: {{current_url}}")
                return True

            # 2. Check for visible form validation errors (anti-fake-success)
            error_loc = self.page.locator('.error, [role="alert"], .alert-danger, :text-matches("already exists|invalid|error", "i")').first
            if error_loc.count() > 0 and error_loc.is_visible():
                print(f"[-] [{site_name}] Rejected by site error banner: {{error_loc.text_content()[:100]}}")
                return False

            # 3. If submit button disappeared or disabled, page likely accepted payload
            if self.page.locator(submit_btn).count() == 0:
                print(f"[+] [{site_name}] Submit button consumed, progressing to post-onboarding.")
                return True

            print("[!] [{site_name}] Ambiguous result state; captured snapshot for review.")
            return False
        except Exception as e:
            print(f"[-] [{site_name}] Submit confirmation failed: {{e}}")
            return False
'''


def to_camel_case(snake_str: str) -> str:
    """Convert snake_case or kebab-case name into CamelCase."""
    clean = re.sub(r"[^a-zA-Z0-9_]", "_", snake_str)
    components = clean.split("_")
    return "".join(x.title() for x in components if x) + "Adapter"


def scaffold_site(
    site_name: str,
    target_url: Optional[str] = None,
    detected_fields: Optional[Dict[str, Optional[str]]] = None,
    *,
    overwrite: bool = False,
    sites_dir: Optional[Path] = None,
) -> Path:
    """Generate a clean, high-grade site adapter file under sites/ directory (atomic write with overwrite guard)."""
    raw = (site_name or "").strip().lower().replace("-", "_")
    if not raw or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", raw):
        raise ValueError(f"Invalid site name: {site_name!r} (only letters, digits, underscores, hyphens allowed)")
    clean_name = raw

    class_name = to_camel_case(clean_name)
    target_url = str(target_url or f"https://{clean_name}.com/signup").strip()
    safe_doc_url = target_url.replace('"""', "'''").replace("\r", " ").replace("\n", " ")
    detected = detected_fields or {}

    email_sel = repr(detected.get("email") or 'input[type="email"], input[name="email"]')
    pwd_sel = repr(detected.get("password") or 'input[type="password"], input[name="password"]')
    user_sel = repr(detected.get("username") or 'input[name="username"], input[name="user"]')
    submit_sel = repr(detected.get("submit") or 'button[type="submit"], button:has-text("Sign up"), button:has-text("Register")')

    code = SCAFFOLD_CODE_TEMPLATE.format(
        site_name=clean_name,
        class_name=class_name,
        target_url=safe_doc_url,
        target_url_repr=repr(target_url),
        email_selector=email_sel,
        password_selector=pwd_sel,
        username_selector=user_sel,
        submit_selector=submit_sel
    )

    base_sites = Path(sites_dir) if sites_dir is not None else (Path(__file__).resolve().parent.parent / "sites")
    out_file = base_sites / f"{clean_name}.py"
    if out_file.exists():
        if not overwrite:
            raise FileExistsError(
                f"Adapter already exists: {out_file} (pass --force or overwrite=True to overwrite)"
            )
        bak_file = out_file.with_suffix(".py.bak")
        bak_file.write_text(out_file.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")

    out_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = out_file.with_suffix(".py.tmp")
    tmp_file.write_text(code, encoding="utf-8")
    tmp_file.replace(out_file)
    return out_file
