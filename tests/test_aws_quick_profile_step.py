"""
Regression: profile.aws.amazon.com can re-render `#/signup/enter-email` as an
editable form (Email + Name) instead of the read-only "email + Change" summary.
When that happens the email field is empty, and submitting the name alone makes
AWS reject the form with "This email is not valid" -- which the adapter used to
report two minutes later as "验证码下发失败".

The fixture reproduces that editable variant: Continue validates the email and
only then swaps in the OTP input.
"""
import pytest

from sites.aws_quick import AwsQuickAdapter, QuickSignupError

REJECTING_FIXTURE = """
<!doctype html><html><body>
<form id="f" onsubmit="event.preventDefault()">
  <h1>Enter your name</h1>
  <label>Email <input data-testid="signup-email-input" type="email" placeholder="username@example.com"></label>
  <div>This email is not valid. The email should be in the format email@example.com and should not be longer than 128 characters.</div>
  <label>Name <input data-testid="signup-full-name-input" type="text"></label>
  <button data-testid="signup-next-button" type="submit">Continue</button>
</form>
</body></html>
"""

FIXTURE = """
<!doctype html><html><body>
<form id="f">
  <h1>Enter your name</h1>
  <label>Email <input data-testid="signup-email-input" type="email" placeholder="username@example.com"></label>
  <div id="err" hidden>This email is not valid. The email should be in the format email@example.com and should not be longer than 128 characters.</div>
  <label>Name <input data-testid="signup-full-name-input" type="text" placeholder="Maria José Silva"></label>
  <button data-testid="signup-next-button" type="submit">Continue</button>
</form>
<div id="otp" hidden>
  <input data-testid="email-verification-form-code-input" type="text">
</div>
<script>
document.getElementById('f').addEventListener('submit', (e) => {
  e.preventDefault();
  const email = document.querySelector('[data-testid="signup-email-input"]').value.trim();
  const valid = /^[^@\\s]+@[^@\\s]+\\.[a-z]{2,}$/i.test(email);
  if (!valid) { document.getElementById('err').hidden = false; return; }
  document.getElementById('f').hidden = true;
  document.getElementById('otp').hidden = false;
});
</script>
</body></html>
"""


@pytest.fixture(scope="module")
def page():
    playwright_api = pytest.importorskip("playwright.sync_api")
    try:
        pw = playwright_api.sync_playwright().start()
        browser = pw.chromium.launch(headless=True)
    except Exception as exc:  # no browser binary in this environment
        pytest.skip(f"chromium unavailable: {exc}")
    try:
        pg = browser.new_page()
        pg.set_content(FIXTURE)
        yield pg
    finally:
        browser.close()
        pw.stop()


def test_rejected_email_reports_the_real_stage():
    playwright_api = pytest.importorskip("playwright.sync_api")
    try:
        pw = playwright_api.sync_playwright().start()
        browser = pw.chromium.launch(headless=True)
    except Exception as exc:
        pytest.skip(f"chromium unavailable: {exc}")
    try:
        page = browser.new_page()
        page.set_content(REJECTING_FIXTURE)
        adapter = AwsQuickAdapter(page, object(), {"output_dir": "./results"})
        identity = {"email": "andrew.bell@example.com", "password": "Secret123!", "full_name": "Andrew Bell"}
        adapter.account_data = dict(identity)
        adapter._ensure_mailbox = lambda ident: None
        adapter._wait_otp_verdict = lambda timeout: adapter._otp_verdict()

        with pytest.raises(QuickSignupError) as exc:
            adapter._submit_name(identity)
        assert exc.value.stage == "profile_name", "email rejection must not be reported as an OTP failure"
    finally:
        browser.close()
        pw.stop()


def test_profile_step_refills_empty_email_before_submitting(page):
    adapter = AwsQuickAdapter(page, object(), {"output_dir": "./results"})
    identity = {"email": "andrew.bell@example.com", "password": "Secret123!", "full_name": "Andrew Bell"}
    adapter.account_data = dict(identity)
    # The mailbox is already rented at this point; only the DOM behaviour is under test.
    adapter._ensure_mailbox = lambda ident: None
    # Collapse the retry backoff: keep the verdict logic, drop the sleeping.
    adapter._wait_otp_verdict = lambda timeout: adapter._otp_verdict()

    try:
        adapter._submit_name(identity)
    except QuickSignupError as exc:
        pytest.fail(f"name step rejected the form: {exc}")

    assert page.locator(AwsQuickAdapter.OTP_INPUT).first.is_visible(), "did not reach the OTP step"
