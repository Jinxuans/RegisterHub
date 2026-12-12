"""
Unit tests for the AWS Quick adapter's anti-fake-success gates.

These tests deliberately avoid launching a browser: they pin the pure decision
logic that prevents a marketing page or an AWS-suspended console from ever being
reported as a successful registration.
"""
import pytest

from core.mail_client import RemailClient
from sites.aws_quick import AwsQuickAdapter, QuickSignupError


class _FakePage:
    """Minimal page stub: the adapter constructor only registers a listener."""

    def on(self, *args, **kwargs):
        return None


def _adapter() -> AwsQuickAdapter:
    adapter = AwsQuickAdapter(_FakePage(), object(), {"output_dir": "./results"})
    adapter.account_data = {"email": "user@example.com", "password": "Secret123!"}
    return adapter


def test_marketing_landing_is_not_a_workspace():
    marketing = (
        "Features Case studies Pricing Download Release notes Sign in Sign up for free "
        "The AI built only for work. Quick connects to your email, chats, and files."
    )
    assert AwsQuickAdapter._looks_like_workspace(marketing) is False


def test_app_shell_text_is_a_workspace_candidate():
    app = "Your feed New chat Spaces Agents Connectors Recent " + ("x" * 200)
    assert AwsQuickAdapter._looks_like_workspace(app) is True


def test_suspended_account_console_raises():
    adapter = _adapter()
    url = "https://account.global.app.aws/settings/535450902120/account"
    with pytest.raises(QuickSignupError) as exc:
        adapter._handle_account_console(url, "Your account is suspended")
    assert exc.value.stage == "account_suspended"
    assert adapter.account_data["aws_account_id"] == "535450902120"


def test_payment_gate_raises():
    adapter = _adapter()
    with pytest.raises(QuickSignupError) as exc:
        adapter._guard_payment_and_phone("add a payment method to continue")
    assert exc.value.stage == "payment_gate"


def test_phone_gate_raises():
    adapter = _adapter()
    with pytest.raises(QuickSignupError) as exc:
        adapter._guard_payment_and_phone("we sent an sms to verify your phone")
    assert exc.value.stage == "phone_gate"


class _StubRemail(RemailClient):
    """RemailClient with a canned inbox and no network access."""

    def __init__(self, messages):
        super().__init__(api_key="stub", project_id=1)
        # _poll() refuses to run without a bound mailbox; give the stub one so the
        # test exercises timestamp filtering rather than the guard clause.
        self._token = "stub-token"
        self.active_address = "stub@example.com"
        self._canned = messages

    def check_messages(self):
        return list(self._canned)


def test_stale_code_from_recycled_mailbox_is_ignored():
    """A reused address still shows the signup code; login must wait for the new one."""
    stale = {"id": 1, "code": "111111", "subject": "signup", "body": "", "received_at": 1000.0}
    fresh = {"id": 2, "code": "222222", "subject": "login", "body": "", "received_at": 5000.0}
    client = _StubRemail([stale, fresh])
    assert client.poll_for_verification_code(timeout_secs=5, pattern=r"\b\d{6}\b", since=4000.0) == "222222"


def test_code_without_timestamp_is_not_treated_as_stale():
    unknown = {"id": 3, "code": "333333", "subject": "", "body": "", "received_at": 0.0}
    client = _StubRemail([unknown])
    assert client.poll_for_verification_code(timeout_secs=5, pattern=r"\b\d{6}\b", since=4000.0) == "333333"


@pytest.mark.parametrize(
    "raw,expected",
    [
        (
            "us.rrp.bestgo.work:10000:USER1:pass",
            "socks5://USER1:pass@us.rrp.bestgo.work:10000",
        ),
        (
            "socks5://us.rrp.bestgo.work:10000:USER1:pass",
            "socks5://USER1:pass@us.rrp.bestgo.work:10000",
        ),
        (
            "USER1:pass@hk.example.live:10000",
            "socks5://USER1:pass@hk.example.live:10000",
        ),
        ("hk.example.live:10000", "socks5://hk.example.live:10000"),
        # An explicit HTTP proxy must keep its scheme: it needs no relay.
        ("http://127.0.0.1:7890", "http://127.0.0.1:7890"),
        ("", ""),
    ],
)
def test_vendor_proxy_spellings_are_normalized(raw, expected):
    """Vendors paste host:port:user:pass; Playwright only accepts a URL."""
    from core.proxy_relay import normalize_proxy

    assert normalize_proxy(raw) == expected


def test_mailbox_budget_defaults_to_one_order():
    """A run must never spend more than one mailbox order unless configured."""
    adapter = AwsQuickAdapter(_FakePage(), object(), {"output_dir": "./results"})
    assert adapter._mailbox_budget == 1

    for configured, expected in ((3, 3), (0, 1), (99, 5), ("bad", 1)):
        adapter = AwsQuickAdapter(
            _FakePage(), object(), {"mail": {"remail": {"max_orders_per_run": configured}}}
        )
        assert adapter._mailbox_budget == expected
