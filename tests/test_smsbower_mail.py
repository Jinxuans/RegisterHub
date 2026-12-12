"""
SMSBower mail provider: order -> code -> close/cancel.

Every HTTP call is stubbed; these tests pin the contract that matters for a
paid provider -- a failed order never yields an address, a pending code keeps
polling, a canceled activation fails loudly, and release() charges only after a
code was actually delivered.
"""
import pytest

import core.mail_client as mc
from core.mail_client import MailboxError, SmsbowerMailClient, build_mail_client


class _Resp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.text = str(payload)

    def json(self):
        return self._payload


class _FakeHttp:
    """Queued responses per endpoint; records every request."""

    def __init__(self, monkeypatch):
        self.calls = []
        self.queues = {}
        monkeypatch.setattr(mc.requests, "get", self._get)

    def _get(self, url, params=None, proxies=None, timeout=None):
        self.calls.append((url.rsplit("/", 1)[-1], dict(params or {})))
        endpoint = url.rsplit("/", 1)[-1]
        queued = self.queues[endpoint]
        payload = queued.pop(0) if isinstance(queued, list) else queued
        return _Resp(payload)

    def endpoint_calls(self, endpoint):
        return [params for name, params in self.calls if name == endpoint]


def _client(**kwargs):
    defaults = {"api_key": "test-key", "service": "aws", "domain": "outlook.com"}
    defaults.update(kwargs)
    return SmsbowerMailClient(**defaults)


def test_create_mailbox_returns_address_and_keeps_mail_id(monkeypatch):
    http = _FakeHttp(monkeypatch)
    http.queues["getActivation"] = {"status": 1, "mail": "buyer@outlook.com", "mailId": 4242}
    client = _client()

    assert client.create_mailbox() == "buyer@outlook.com"
    assert client.mail_id == 4242
    params = http.endpoint_calls("getActivation")[0]
    assert params["service"] == "aws" and params["domain"] == "outlook.com"
    assert params["api_key"] == "test-key"


def test_failed_order_raises_and_exposes_no_address(monkeypatch):
    http = _FakeHttp(monkeypatch)
    http.queues["getActivation"] = {"status": 0, "error": "Insufficient balance"}
    client = _client()

    with pytest.raises(MailboxError, match="Insufficient balance"):
        client.create_mailbox()
    assert client.active_address is None and client.mail_id is None


def test_order_without_address_or_id_is_rejected(monkeypatch):
    http = _FakeHttp(monkeypatch)
    http.queues["getActivation"] = {"status": 1, "mail": "", "mailId": None}

    with pytest.raises(MailboxError, match="no address/mailId"):
        _client().create_mailbox()


def test_poll_waits_out_pending_code_and_returns_match(monkeypatch):
    http = _FakeHttp(monkeypatch)
    http.queues["getActivation"] = {"status": 1, "mail": "buyer@outlook.com", "mailId": 7}
    http.queues["getCode"] = [
        {"status": 0, "error": "Code has not been received yet, please try again later"},
        {"status": 1, "code": "135790"},
    ]
    client = _client()
    client.create_mailbox()

    code = client.poll_for_verification_code(timeout_secs=5, first_interval=0, max_interval=0)
    assert code == "135790"
    assert client._code_delivered is True


def test_poll_ignores_code_that_does_not_match_pattern(monkeypatch):
    http = _FakeHttp(monkeypatch)
    http.queues["getActivation"] = {"status": 1, "mail": "buyer@outlook.com", "mailId": 7}
    http.queues["getCode"] = [{"status": 1, "code": "AB-12"}, {"status": 1, "code": "654321"}]
    client = _client()
    client.create_mailbox()

    assert client.poll_for_verification_code(timeout_secs=5, first_interval=0, max_interval=0) == "654321"


def test_canceled_activation_fails_loudly(monkeypatch):
    http = _FakeHttp(monkeypatch)
    http.queues["getActivation"] = {"status": 1, "mail": "buyer@outlook.com", "mailId": 7}
    http.queues["getCode"] = {"status": 0, "error": "Activation is already canceled"}
    client = _client()
    client.create_mailbox()

    with pytest.raises(MailboxError, match="canceled"):
        client.poll_for_verification_code(timeout_secs=5, first_interval=0, max_interval=0)


def test_release_charges_after_code_and_cancels_without_one(monkeypatch):
    http = _FakeHttp(monkeypatch)
    http.queues["getActivation"] = [
        {"status": 1, "mail": "one@outlook.com", "mailId": 11},
        {"status": 1, "mail": "two@outlook.com", "mailId": 12},
    ]
    http.queues["getCode"] = {"status": 1, "code": "111111"}
    http.queues["setStatus"] = {"status": 1, "message": "Success"}

    used = _client()
    used.create_mailbox()
    used.poll_for_verification_code(timeout_secs=5, first_interval=0, max_interval=0)
    used.release()

    unused = _client()
    unused.create_mailbox()
    unused.release()

    statuses = [p["status"] for p in http.endpoint_calls("setStatus")]
    assert statuses == [3, 2], "a delivered code must be closed (3), an unused mailbox cancelled (2)"
    assert used.mail_id is None and unused.mail_id is None


def test_link_extraction_is_unsupported(monkeypatch):
    _FakeHttp(monkeypatch)
    with pytest.raises(MailboxError, match="验证码"):
        _client().poll_for_verification_link(timeout_secs=1)


def test_factory_builds_smsbower_from_config():
    client = build_mail_client({"mail": {"provider": "smsbower", "smsbower": {
        "api_key": "cfg-key", "service": "aws", "domain": "icloud.com"}}})
    assert isinstance(client, SmsbowerMailClient)
    assert client.service == "aws" and client.domain == "icloud.com"


def test_factory_rejects_missing_service():
    with pytest.raises(MailboxError, match="service"):
        build_mail_client({"mail": {"provider": "smsbower", "smsbower": {"api_key": "cfg-key"}}})
