"""v1.4.0 Community Edition backend stability tests (100% offline).

Covers:
  1. Python stdlib-only import gate across stream_loop_guard, llm_client, ai_agent.
  2. StreamLoopMonitor detection rules, zero false positives, tag stripper, retry classifier.
  3. llm_client:
     - StreamLoopMonitor wired into OpenAI Chat / Anthropic Messages / OpenAI Responses SSE.
     - Cross-turn reasoning_content stripping before last_user_idx & current-turn sanitization.
     - Single-channel pre-first-token transient SSL/EOF backoff (0.8 -> 2.0 -> 4.0, max 3 retries),
       honoring stop_event, never retrying 400/401/402/403 or committed mid-stream drops.
  4. ai_agent:
     - Anti-loop hygiene rule injected into effective system prompt.
     - loop_aborted -> non-persistent stream_reset + llm_notice, transient nudge not persisted,
       keeps /goal alive, 3x/5min budget exhaustion.
     - stream_mid_error -> 3x/10min auto-revive (3s -> 7s -> 15s), excludes 4xx & manual stop.
     - Same-turn sanitized thinking preserved on tool_calls and stripped across user turns.
  5. solver & pilot:
     - Anti-misclick guards (invisible reCAPTCHA, zero/tiny/hidden widgets, OAuth buttons).
     - Custom turnstile-token / name*="turnstile" field support (excluding sitekey).
     - Click cooldown (default 5.0s) & immediate OAuth redirect abort.
"""

from __future__ import annotations

import ast
import http.client
import io
import json
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from core import ai_agent, llm_client, pilot, solver
from core.stream_loop_guard import (
    StreamLoopMonitor,
    is_retryable_stream_error,
    strip_degenerate_thinking_tags,
)


# =========================================================================
# 1. Stdlib-only gate & StreamLoopMonitor unit tests
# =========================================================================


def test_stdlib_only_imports_include_stream_loop_guard() -> None:
    stdlib_names = set(getattr(sys, "stdlib_module_names", ()))
    allowed_local = {"core"}
    for rel in ("core/stream_loop_guard.py", "core/llm_client.py", "core/ai_agent.py"):
        src = (ai_agent.ROOT_DIR / rel).read_text(encoding="utf-8")
        tree = ast.parse(src, filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in stdlib_names or top in allowed_local, f"Non-stdlib import {top!r} in {rel}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                assert top in stdlib_names or top in allowed_local, f"Non-stdlib from-import {top!r} in {rel}"


def test_stream_loop_monitor_detections_and_zero_false_positives() -> None:
    # 1) bad-tag-spam
    mon_spam = StreamLoopMonitor()
    assert mon_spam.feed("thinking", "正常思考开场，准备分析表单。") is None
    hit = mon_spam.feed("thinking", "</parameter>\n</invoke>\n</parameter>")
    assert hit is not None and hit.reason == "bad-tag-spam" and hit.channel == "thinking"

    # 2) high-freq bad-token & </think> leak
    mon_tok = StreamLoopMonitor()
    hit_tok = None
    for i in range(10):
        hit_tok = mon_tok.feed("thinking", f"段落{i} 包含异常 </invoke> 标签。")
        if hit_tok is not None:
            break
    assert hit_tok is not None and hit_tok.reason == "bad-token"

    mon_th = StreamLoopMonitor()
    hit_th = None
    for i in range(5):
        hit_th = mon_th.feed("text", f"正文第{i}段泄露了 </think> 结束标记。")
        if hit_th is not None:
            break
    assert hit_th is not None and hit_th.reason == "bad-token" and hit_th.channel == "text"

    # 3) tail-repeat & sentence-loop
    mon_rep = StreamLoopMonitor()
    hit_rep = None
    for _ in range(8):
        hit_rep = mon_rep.feed("thinking", "现在重新检查接口返回结果并重试一次。")
        if hit_rep is not None:
            break
    assert hit_rep is not None and hit_rep.reason == "tail-repeat"

    mon_sent = StreamLoopMonitor()
    pad = "\n".join(f"第{k:02d}步背景：检查 /api/v{k}/status 字段和响应头均正常。" for k in range(36)) + "\n"
    assert mon_sent.feed("thinking", pad) is None
    loop_sent = "我需要再次仔细确认刚才的请求参数是否完整并且没有遗漏字段"
    hit_sent = None
    for i in range(9):
        hit_sent = mon_sent.feed("thinking", f"插曲{i}。\n{loop_sent}。\n")
        if hit_sent is not None:
            break
    assert hit_sent is not None and hit_sent.reason == "sentence-loop"

    # 4) shingle-collapse & reasoning-cap
    mon_sh = StreamLoopMonitor(shingle_min_total=6000, shingle_window=6000, thinking_hard_cap=50000)
    variants = [
        "方案甲检查登录接口参数与请求头结构是否符合规范，确认无误后继续下一步。",
        "方案乙核对登录接口参数与请求头结构是否符合规范，确认无误后继续下一步。",
        "方案丙复查登录接口参数与请求头结构是否符合规范，确认无误后继续下一步。",
    ]
    hit_sh = None
    for i in range(260):
        hit_sh = mon_sh.feed("thinking", f"[{i % 3}] {variants[i % 3]}\n")
        if hit_sh is not None:
            break
    assert hit_sh is not None and hit_sh.reason in ("shingle-collapse", "sentence-loop", "tail-repeat")

    mon_cap = StreamLoopMonitor(shingle_min_total=10000, shingle_window=6000, thinking_hard_cap=12000)
    hit_cap = None
    for i in range(500):
        hit_cap = mon_cap.feed("thinking", f"独立条目_{i:04d}_载荷_{i * 7919 % 99991}_坐标_{i * 31}；")
        if hit_cap is not None:
            break
    assert hit_cap is not None and hit_cap.reason == "reasoning-cap"

    # 5) Zero false positives on normal Markdown tables, code blocks, single mention, long unique thinking
    mon_ok = StreamLoopMonitor()
    md = "| A | B |\n| --- | --- |\n| 1 | 2 |\n" + "-" * 120 + "\n" + "=" * 120 + "\n"
    assert mon_ok.feed("text", md) is None
    assert mon_ok.feed("text", "说明：上游偶发泄露 `</parameter></invoke>` 已做清洗。") is None
    code = "```python\n" + "\n".join(f"    items.append(step_{i}(x={i}))" for i in range(50)) + "\n```\n"
    assert mon_ok.feed("text", code) is None
    for i in range(480):
        seg = f"步骤{i:03d}：验证 /api/v{i % 7}/p/{i} 响应哈希 h_{i * 104729 % 999983} 状态 {200 + (i % 5)}。\n"
        assert mon_ok.feed("thinking", seg) is None


def test_strip_degenerate_tags_and_retryable_classifier() -> None:
    dirty = "先检查表单。\n</parameter>\n</invoke>\n</parameter>\n再调 probe_url。"
    cleaned = strip_degenerate_thinking_tags(dirty)
    assert "</invoke>" not in cleaned
    assert "先检查表单。" in cleaned and "再调 probe_url。" in cleaned

    single = "日志里出现过 </invoke> 一次。"
    assert strip_degenerate_thinking_tags(single) == single

    assert is_retryable_stream_error(200, "LLM 流式输出中途中断: [WinError 10054] forcibly closed") is True
    assert is_retryable_stream_error(502, "Bad Gateway") is True
    assert is_retryable_stream_error(429, "Too Many Requests") is True
    assert is_retryable_stream_error(408, "Request Timeout") is True
    assert is_retryable_stream_error(400, "invalid_request") is False
    assert is_retryable_stream_error(401, "invalid_api_key") is False
    assert is_retryable_stream_error(402, "insufficient balance") is False
    assert is_retryable_stream_error(403, "Forbidden") is False
    assert is_retryable_stream_error(200, "已手动停止") is False


# =========================================================================
# 2. core/llm_client.py — 3-format loop guard, reasoning strip, SSL/EOF retry
# =========================================================================


class _FakeSSEStreamResp:
    def __init__(
        self,
        lines: List[str],
        *,
        raise_after: Optional[BaseException] = None,
        status: int = 200,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self._lines = [ln if ln.endswith("\n") else (ln + "\n") for ln in lines]
        self._idx = 0
        self._raise_after = raise_after
        self.status = status
        self.headers = headers or {"Content-Type": "text/event-stream"}
        self.closed = False
        self.read_lines = 0

    def readline(self) -> bytes:
        if self._idx < len(self._lines):
            ln = self._lines[self._idx]
            self._idx += 1
            self.read_lines += 1
            return ln.encode("utf-8")
        if self._raise_after is not None:
            exc = self._raise_after
            self._raise_after = None
            raise exc
        return b""

    def read(self, n: int = -1) -> bytes:
        body = "".join(self._lines).encode("utf-8")
        return body if n < 0 else body[:n]

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> "_FakeSSEStreamResp":
        return self

    def __exit__(self, *args: Any) -> bool:
        self.close()
        return False


class _FakeOpener:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls = 0

    def open(self, req: Any, timeout: Any = None) -> Any:
        self.calls += 1
        return self._handler(req, self.calls)


def _init_llm_cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_file = tmp_path / "results" / "llm_config.json"
    monkeypatch.setattr(llm_client, "LLM_CONFIG_FILE", cfg_file)
    llm_client.save_llm_config({
        "base_url": "https://api.example.com/v1",
        "model": "deepseek-reasoner",
        "api_key": "sk-v140-test-1234567890",
    })


@pytest.mark.parametrize(
    ("fmt", "sse_lines", "expected_reason", "expected_channel", "stop_line_idx"),
    [
        (
            "openai",
            [
                'data: {"choices":[{"delta":{"reasoning_content":"正常思考开场。"}}]}',
                'data: {"choices":[{"delta":{"reasoning_content":"</parameter></invoke></parameter>"}}]}',
                'data: {"choices":[{"delta":{"reasoning_content":"后续不应被消费"}}]}',
                "data: [DONE]",
            ],
            "bad-tag-spam",
            "thinking",
            2,
        ),
        (
            "anthropic",
            [
                'event: content_block_delta',
                'data: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"正常思考。"}}',
                'event: content_block_delta',
                'data: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"</invoke></parameter></invoke>"}}',
                'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"never reached"}}',
            ],
            "bad-tag-spam",
            "thinking",
            4,
        ),
        (
            "openai-responses",
            [
                'data: {"type":"response.output_text.delta","delta":"开始回复。"}',
                'data: {"type":"response.output_text.delta","delta":"</tool_call></invoke></parameter>"}',
                'data: {"type":"response.output_text.delta","delta":"never reached"}',
            ],
            "bad-tag-spam",
            "text",
            2,
        ),
    ],
)
def test_stream_loop_monitor_aborts_across_all_three_formats(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fmt: str,
    sse_lines: List[str],
    expected_reason: str,
    expected_channel: str,
    stop_line_idx: int,
) -> None:
    _init_llm_cfg(tmp_path, monkeypatch)
    fake_resp = _FakeSSEStreamResp(sse_lines)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **kw: _FakeOpener(lambda _r, _n: fake_resp))

    res = llm_client.stream_chat_completion(
        messages=[{"role": "user", "content": "hi"}],
        config_override={"format": fmt},
    )
    assert res["ok"] is False
    assert res["loop_aborted"] is True
    assert res["loop_reason"] == expected_reason
    assert res["loop_channel"] == expected_channel
    assert fake_resp.closed is True
    assert fake_resp.read_lines == stop_line_idx


def test_prepare_openai_chat_messages_strips_cross_turn_and_sanitizes_current_turn() -> None:
    messages = [
        {"role": "user", "content": "第1轮提问"},
        {
            "role": "assistant",
            "content": None,
            "reasoning_content": "旧轮次脏思考 </parameter></invoke></parameter>",
            "thinking": "旧轮次 thinking",
            "thinking_blocks": [{"type": "thinking", "thinking": "old"}],
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "list_adapters", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": '{"ok":true}'},
        {"role": "assistant", "content": "第1轮完成", "reasoning_content": "旧思考残留"},
        {"role": "user", "content": "第2轮提问"},
        {
            "role": "assistant",
            "content": None,
            "reasoning_content": "",
            "thinking": "本轮有效思考\n</parameter></invoke></parameter>\n准备调用工具",
            "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "probe_url", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c2", "content": '{"ok":true}'},
    ]

    prepared = llm_client._prepare_openai_chat_messages(messages, "sys prompt")
    assert prepared[0] == {"role": "system", "content": "sys prompt"}

    asst_msgs = [m for m in prepared if m.get("role") == "assistant"]
    assert len(asst_msgs) == 3

    # Strictly stripped before last_user_idx
    for old_asst in asst_msgs[:2]:
        assert "reasoning_content" not in old_asst
        assert "thinking" not in old_asst
        assert "thinking_blocks" not in old_asst

    # Current turn preserved, sanitized, and raw thinking/thinking_blocks removed
    cur_asst = asst_msgs[2]
    assert "thinking" not in cur_asst
    assert "本轮有效思考" in cur_asst["reasoning_content"]
    assert "准备调用工具" in cur_asst["reasoning_content"]
    assert "</invoke>" not in cur_asst["reasoning_content"]


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: ssl.SSLEOFError(8, "EOF occurred in violation of protocol (_ssl.c:1000)"),
        lambda: urllib.error.URLError(ssl.SSLEOFError(8, "EOF occurred in violation of protocol")),
        lambda: http.client.RemoteDisconnected("Remote end closed connection without response"),
        lambda: ConnectionResetError(10054, "An existing connection was forcibly closed by the remote host"),
        lambda: BrokenPipeError("Broken pipe"),
    ],
)
def test_single_channel_pre_first_token_transient_ssl_eof_retries_3x_backoff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exc_factory: Any,
) -> None:
    _init_llm_cfg(tmp_path, monkeypatch)
    sleeps: List[float] = []
    monkeypatch.setattr(llm_client, "_sleep_cancellable", lambda d, _ev=None: (sleeps.append(d), False)[1])

    # 1) stream_chat_completion: fails 3 times pre-first-token, succeeds on 4th
    notices: List[Dict[str, Any]] = []
    stream_ok = _FakeSSEStreamResp([
        'data: {"choices":[{"delta":{"content":"恢复成功"},"finish_reason":"stop"}]}',
        "data: [DONE]",
    ])

    def _stream_handler(_req: Any, attempt: int) -> Any:
        if attempt == 1:
            raise exc_factory()
        if attempt in (2, 3):
            # Pre-first-token readline() drop
            return _FakeSSEStreamResp([], raise_after=exc_factory())
        return stream_ok

    opener_s = _FakeOpener(_stream_handler)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **kw: opener_s)

    res = llm_client.stream_chat_completion(
        messages=[{"role": "user", "content": "hi"}],
        on_event=lambda ev: notices.append(ev) if ev.get("type") == "llm_notice" else None,
    )
    assert res["ok"] is True
    assert res["content"] == "恢复成功"
    assert opener_s.calls == 4
    assert sleeps == [0.8, 2.0, 4.0]
    assert len(notices) == 3 and all(n.get("kind") == "network_retry" for n in notices)

    # 2) chat_completion: all 4 attempts fail -> retries exactly 3 times (0.8, 2.0, 4.0) then raises
    sleeps.clear()
    opener_c = _FakeOpener(lambda _r, _n: (_ for _ in ()).throw(exc_factory()))
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **kw: opener_c)
    with pytest.raises(llm_client.LLMClientError):
        llm_client.chat_completion(messages=[{"role": "user", "content": "hi"}])
    assert opener_c.calls == 4
    assert sleeps == [0.8, 2.0, 4.0]


@pytest.mark.parametrize("status_code", [400, 401, 402, 403])
def test_single_channel_never_retries_4xx_or_manual_stop_or_committed_mid_stream(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
) -> None:
    _init_llm_cfg(tmp_path, monkeypatch)
    sleeps: List[float] = []
    monkeypatch.setattr(llm_client, "_sleep_cancellable", lambda d, _ev=None: (sleeps.append(d), False)[1])

    def _http_err(req: Any, _n: int) -> Any:
        raise urllib.error.HTTPError(
            req.full_url,
            status_code,
            f"HTTP {status_code}",
            {},
            io.BytesIO(f'{{"error":{{"message":"fatal {status_code}"}}}}'.encode("utf-8")),
        )

    opener_s = _FakeOpener(_http_err)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **kw: opener_s)
    with pytest.raises(llm_client.LLMClientError) as ei:
        llm_client.stream_chat_completion(messages=[{"role": "user", "content": "hi"}])
    assert ei.value.status_code == status_code
    assert opener_s.calls == 1
    assert sleeps == []

    opener_c = _FakeOpener(_http_err)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **kw: opener_c)
    with pytest.raises(llm_client.LLMClientError) as ei2:
        llm_client.chat_completion(messages=[{"role": "user", "content": "hi"}])
    assert ei2.value.status_code == status_code
    assert opener_c.calls == 1
    assert sleeps == []


def test_single_channel_stop_event_and_mid_stream_committed_error_classification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _init_llm_cfg(tmp_path, monkeypatch)

    # 1) stop_event set during backoff immediately aborts without 2nd attempt
    stop_ev = threading.Event()
    sleeps: List[float] = []

    def _cancel_sleep(delay_s: float, ev: Optional[threading.Event] = None) -> bool:
        sleeps.append(delay_s)
        if ev is not None:
            ev.set()
        return True

    monkeypatch.setattr(llm_client, "_sleep_cancellable", _cancel_sleep)
    opener_ssl = _FakeOpener(lambda _r, _n: (_ for _ in ()).throw(ssl.SSLEOFError(8, "EOF occurred in violation of protocol")))
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **kw: opener_ssl)

    res_abort = llm_client.stream_chat_completion(
        messages=[{"role": "user", "content": "hi"}],
        stop_event=stop_ev,
    )
    assert res_abort["ok"] is False and res_abort.get("aborted") is True
    assert opener_ssl.calls == 1
    assert sleeps == [0.8]

    # 2) Already committed partial token -> NEVER replays in llm_client, returns stream_mid_error=True, retryable_mid_error=True
    sleeps.clear()
    monkeypatch.setattr(llm_client, "_sleep_cancellable", lambda d, _ev=None: (sleeps.append(d), False)[1])
    mid_drop_resp = _FakeSSEStreamResp(
        ['data: {"choices":[{"delta":{"content":"已经输出前半句"}}]}'],
        raise_after=ConnectionResetError(10054, "An existing connection was forcibly closed by the remote host"),
    )
    opener_mid = _FakeOpener(lambda _r, _n: mid_drop_resp)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **kw: opener_mid)

    res_mid = llm_client.stream_chat_completion(messages=[{"role": "user", "content": "hi"}])
    assert res_mid["ok"] is False
    assert res_mid["stream_mid_error"] is True
    assert res_mid["retryable_mid_error"] is True
    assert res_mid["partial_content"] == "已经输出前半句"
    assert opener_mid.calls == 1
    assert sleeps == []

    # 3) Mid-stream SSE 401 error -> retryable_mid_error=False
    mid_401 = _FakeSSEStreamResp([
        'data: {"choices":[{"delta":{"content":"前半句"}}]}',
        'data: {"error":{"code":401,"message":"invalid_api_key"}}',
    ])
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **kw: _FakeOpener(lambda _r, _n: mid_401))
    res_401 = llm_client.stream_chat_completion(messages=[{"role": "user", "content": "hi"}])
    assert res_401["ok"] is False
    assert res_401["stream_mid_error"] is True
    assert res_401["retryable_mid_error"] is False
    assert res_401["status_code"] == 401


# =========================================================================
# 3. core/ai_agent.py — loop recovery, mid-stream revive, hygiene prompt
# =========================================================================


def _isolate_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    res_dir = tmp_path / "results"
    sessions_dir = res_dir / "agent_sessions"
    res_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(ai_agent, "RESULTS_DIR", res_dir)
    monkeypatch.setattr(ai_agent, "AGENT_SESSIONS_DIR", sessions_dir)
    monkeypatch.setattr(ai_agent.agent_manager, "_sessions", {})
    return sessions_dir


def _wait_done(sess: ai_agent.AgentSession, timeout_s: float = 5.0) -> str:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if sess.status not in ("running", "waiting_approval"):
            return sess.status
        time.sleep(0.02)
    return sess.status


def test_agent_system_prompt_includes_anti_loop_hygiene_rule() -> None:
    p_default = ai_agent.SingleAgentManager._build_effective_system_prompt({})
    assert "输出与思考卫生纪律" in p_default
    assert "</parameter>" in p_default
    assert "原地复读" in p_default

    p_custom = ai_agent.SingleAgentManager._build_effective_system_prompt({"system_prompt": "Custom prompt."})
    assert p_custom.startswith("Custom prompt.")
    assert "输出与思考卫生纪律" in p_custom
    # Idempotent if already present
    assert ai_agent.SingleAgentManager._build_effective_system_prompt({"system_prompt": p_custom}).count("输出与思考卫生纪律") == 1


def test_agent_loop_aborted_resets_live_stream_retries_with_transient_nudge_and_keeps_goal_alive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions_dir = _isolate_agent(tmp_path, monkeypatch)
    seen_calls: List[Dict[str, Any]] = []
    call_idx = {"n": 0}

    def _fake_stream(messages, tools=None, system_prompt="", **kwargs):
        call_idx["n"] += 1
        seen_calls.append({
            "messages": json.loads(json.dumps(messages)),
            "system_prompt": system_prompt,
        })
        if call_idx["n"] == 1:
            return {
                "ok": False,
                "loop_aborted": True,
                "loop_reason": "bad-tag-spam",
                "loop_detail": "检测到连续闭合内部标签刷屏",
                "loop_channel": "thinking",
                "partial_thinking": "</parameter></invoke></parameter>",
                "model": "deepseek-reasoner",
                "profile_name": "DeepSeek",
                "error": "流式循环熔断(bad-tag-spam)",
            }
        return {
            "ok": True,
            "content": "纠偏后任务顺利完成。[GOAL_DONE]",
            "thinking": "简短清晰思考。",
            "tool_calls": [],
            "usage": {"prompt_tokens": 100, "completion_tokens": 25, "total_tokens": 125},
            "model": "deepseek-reasoner",
            "finish_reason": "stop",
        }

    monkeypatch.setattr(llm_client, "stream_chat_completion", _fake_stream)

    sess = ai_agent.agent_manager.create_session(title="Loop Recovery Goal")
    _, live_q = sess.subscribe(keep_open=True)
    try:
        ai_agent.agent_manager.send_message(sess.id, "/goal 完成目标验证", goal_mode=True)
        assert _wait_done(sess) == "done"

        live_evs: List[Dict[str, Any]] = []
        while not live_q.empty():
            it = live_q.get_nowait()
            if isinstance(it, dict):
                live_evs.append(it)
    finally:
        sess.unsubscribe(live_q)

    assert len(seen_calls) == 2
    assert "输出与思考卫生纪律" in seen_calls[0]["system_prompt"]
    # Retry carries transient nudge
    assert "系统自动纠偏" in str(seen_calls[1]["messages"][-1].get("content") or "")

    # Transient nudge & degenerate tags NEVER persisted to llm history (sess.messages) or disk
    assert all("系统自动纠偏" not in str(m.get("content") or "") for m in sess.messages)
    assert all("</invoke>" not in str(m.get("thinking") or "") for m in sess.messages)
    assert all(m.get("role") != "llm_notice" for m in sess.messages)

    # stream_reset emitted ONLY ephemerally to live subscriber, NEVER persisted in sess.events or disk
    assert any(e.get("type") == "stream_reset" and e.get("reason") == "loop_guard" for e in live_evs)
    assert not any(e.get("type") == "stream_reset" for e in sess.events)

    disk_obj = json.loads((sessions_dir / f"{sess.id}.json").read_text(encoding="utf-8"))
    assert not any(e.get("type") == "stream_reset" for e in disk_obj["events"])
    assert all("系统自动纠偏" not in str(m.get("content") or "") for m in disk_obj["messages"])

    # llm_notice recorded cleanly in events
    notice_evs = [e for e in sess.events if e.get("type") == "llm_notice"]
    assert len(notice_evs) == 1
    assert notice_evs[0]["item"]["kind"] == "stream_loop_guard"

    # /goal stayed alive across loop retry and achieved completion
    assert sess.goal_state is not None and sess.goal_state["status"] == "achieved"


def test_agent_loop_aborted_exhausts_3x_budget_and_blocks_goal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_agent(tmp_path, monkeypatch)
    calls = {"n": 0}

    def _always_loop(*args, **kwargs):
        calls["n"] += 1
        return {
            "ok": False,
            "loop_aborted": True,
            "loop_reason": "tail-repeat",
            "loop_detail": "重复打转",
            "loop_channel": "thinking",
            "model": "deepseek-reasoner",
            "profile_name": "DeepSeek",
            "error": "流式循环熔断",
        }

    monkeypatch.setattr(llm_client, "stream_chat_completion", _always_loop)
    sess = ai_agent.agent_manager.create_session(title="Loop Exhaust")
    ai_agent.agent_manager.send_message(sess.id, "/goal 跑通目标站", goal_mode=True)
    assert _wait_done(sess) == "error"

    # 1 initial + 3 retries = 4 calls total
    assert calls["n"] == 4
    assert "防循环熔断" in sess.last_error
    assert sess.goal_state is not None and sess.goal_state["active"] is False
    assert sess.goal_state["status"] == "blocked"
    assert all("系统自动纠偏" not in str(m.get("content") or "") for m in sess.messages)


def test_agent_mid_stream_auto_revive_backoff_4xx_exclusion_and_manual_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_agent(tmp_path, monkeypatch)

    # --- A. 3 retryable mid-stream drops -> revives with exact (3.0, 7.0, 15.0) backoff and recovers on 4th ---
    waited_backoffs: List[float] = []
    orig_wait = threading.Event.wait

    def _fast_wait(self_ev: threading.Event, timeout: Optional[float] = None) -> bool:
        if timeout in (3.0, 7.0, 15.0):
            waited_backoffs.append(float(timeout))
            return self_ev.is_set()
        return orig_wait(self_ev, timeout)

    monkeypatch.setattr(threading.Event, "wait", _fast_wait)
    calls_a = {"n": 0}

    def _flaky_3x(*args, **kwargs):
        calls_a["n"] += 1
        if calls_a["n"] <= 3:
            return {
                "ok": False,
                "stream_mid_error": True,
                "retryable_mid_error": True,
                "status_code": 502,
                "error": "LLM 流式输出中途中断: Bad Gateway",
                "model": "deepseek-reasoner",
                "profile_name": "DeepSeek",
            }
        return {
            "ok": True,
            "content": "第4次复活成功。[GOAL_DONE]",
            "thinking": "",
            "tool_calls": [],
            "usage": {"prompt_tokens": 60, "completion_tokens": 15, "total_tokens": 75},
            "model": "deepseek-reasoner",
            "finish_reason": "stop",
        }

    monkeypatch.setattr(llm_client, "stream_chat_completion", _flaky_3x)
    s_a = ai_agent.agent_manager.create_session(title="Revive 3x")
    _, q_a = s_a.subscribe(keep_open=True)
    try:
        ai_agent.agent_manager.send_message(s_a.id, "/goal 瞬断复活测试", goal_mode=True)
        assert _wait_done(s_a) == "done"
        evs_a = []
        while not q_a.empty():
            it = q_a.get_nowait()
            if isinstance(it, dict):
                evs_a.append(it)
    finally:
        s_a.unsubscribe(q_a)

    assert calls_a["n"] == 4
    assert waited_backoffs == [3.0, 7.0, 15.0]
    assert sum(1 for e in evs_a if e.get("type") == "stream_reset" and e.get("reason") == "stream_revive") == 3
    assert not any(e.get("type") == "stream_reset" for e in s_a.events)
    assert sum(1 for e in s_a.events if e.get("type") == "llm_notice" and e["item"]["kind"] == "stream_revive") == 3
    assert s_a.goal_state is not None and s_a.goal_state["status"] == "achieved"

    # --- B. 4xx (400/401/402/403) NEVER revives ---
    monkeypatch.setattr(threading.Event, "wait", orig_wait)
    for bad_sc in (400, 401, 402, 403):
        calls_b = {"n": 0}

        def _fatal_4xx(*args, _sc=bad_sc, **kwargs):
            calls_b["n"] += 1
            return {
                "ok": False,
                "stream_mid_error": True,
                "retryable_mid_error": False,
                "status_code": _sc,
                "error": f"HTTP {_sc}: fatal error",
                "model": "deepseek-reasoner",
            }

        monkeypatch.setattr(llm_client, "stream_chat_completion", _fatal_4xx)
        s_b = ai_agent.agent_manager.create_session(title=f"NoRevive {bad_sc}")
        ai_agent.agent_manager.send_message(s_b.id, "测试 4xx 不复活")
        assert _wait_done(s_b) == "error"
        assert calls_b["n"] == 1

    # --- C. Manual stop during backoff exits immediately as stopped ---
    monkeypatch.setattr(ai_agent, "_STREAM_REVIVE_BACKOFFS_S", (5.0,))
    entered = threading.Event()
    calls_c = {"n": 0}

    def _slow_mid_err(*args, **kwargs):
        calls_c["n"] += 1
        entered.set()
        return {
            "ok": False,
            "stream_mid_error": True,
            "retryable_mid_error": True,
            "status_code": 503,
            "error": "Service Unavailable",
            "model": "deepseek-reasoner",
        }

    monkeypatch.setattr(llm_client, "stream_chat_completion", _slow_mid_err)
    s_c = ai_agent.agent_manager.create_session(title="Stop During Revive")
    ai_agent.agent_manager.send_message(s_c.id, "测试退避期人工停止")
    assert entered.wait(timeout=2.0)
    time.sleep(0.05)
    t0 = time.perf_counter()
    ai_agent.agent_manager.stop_session(s_c.id)
    assert _wait_done(s_c) == "stopped"
    assert (time.perf_counter() - t0) < 1.0
    assert calls_c["n"] == 1


    # --- D. Exhausting 3x revive budget (4th drop) terminates with error & surfaces partial content ---
    monkeypatch.setattr(ai_agent, "_STREAM_REVIVE_BACKOFFS_S", (0.005, 0.005, 0.005))
    calls_d = {"n": 0}

    def _always_mid_drop(*args, **kwargs):
        calls_d["n"] += 1
        return {
            "ok": False,
            "stream_mid_error": True,
            "retryable_mid_error": True,
            "status_code": 502,
            "partial_content": "截断前部分输出",
            "error": "Bad Gateway",
            "model": "deepseek-reasoner",
        }

    monkeypatch.setattr(llm_client, "stream_chat_completion", _always_mid_drop)
    s_d = ai_agent.agent_manager.create_session(title="Revive Exhaust")
    ai_agent.agent_manager.send_message(s_d.id, "测试复活耗尽")
    assert _wait_done(s_d) == "error"
    assert calls_d["n"] == 4
    assert any(
        ev.get("type") == "assistant_msg" and "截断前部分输出" in str(ev.get("content") or "")
        for ev in s_d.events
    )


def test_agent_sanitizes_same_turn_tool_thinking_and_strips_on_next_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_agent(tmp_path, monkeypatch)
    monkeypatch.setattr(ai_agent, "tool_list_adapters", lambda: {"ok": True, "count": 0, "adapters": []})
    step_n = {"n": 0}

    def _thinking_tool_chat(*args, **kwargs):
        step_n["n"] += 1
        if step_n["n"] == 1:
            return {
                "ok": True,
                "content": "",
                "thinking": "先看适配器列表\n</parameter></invoke></parameter>\n执行工具。",
                "tool_calls": [
                    {"id": "tc_th_1", "type": "function", "function": {"name": "list_adapters", "arguments": "{}"}}
                ],
                "usage": {"prompt_tokens": 40, "completion_tokens": 20, "total_tokens": 60},
                "model": "deepseek-reasoner",
                "finish_reason": "tool_calls",
            }
        return {
            "ok": True,
            "content": "列表为空。",
            "thinking": "收尾思考。",
            "tool_calls": [],
            "usage": {"prompt_tokens": 80, "completion_tokens": 10, "total_tokens": 90},
            "model": "deepseek-reasoner",
            "finish_reason": "stop",
        }

    monkeypatch.setattr(llm_client, "stream_chat_completion", _thinking_tool_chat)
    sess = ai_agent.agent_manager.create_session(title="Thinking Strip Flow")
    ai_agent.agent_manager.send_message(sess.id, "列出适配器")
    assert _wait_done(sess) == "done"

    asst_tool = next(m for m in sess.messages if m.get("role") == "assistant" and m.get("tool_calls"))
    assert "先看适配器列表" in asst_tool.get("thinking", "")
    assert "</invoke>" not in asst_tool.get("thinking", "")

    # On next user turn, _prepare_openai_chat_messages strips old turn's reasoning_content completely
    wire_next = llm_client._prepare_openai_chat_messages(
        sess.messages + [{"role": "user", "content": "第2轮新问题"}],
        "sys",
    )
    assert all("reasoning_content" not in m and "thinking" not in m for m in wire_next if m.get("role") == "assistant")


# =========================================================================
# 4. core/solver.py & core/pilot.py — Captcha anti-misclick & OAuth abort
# =========================================================================


class _FakeLocator:
    def __init__(self, count: int = 0, visible: bool = False, box: Optional[Dict[str, float]] = None) -> None:
        self._count = count
        self._visible = visible
        self._box = box
        self.clicks = 0

    @property
    def first(self) -> "_FakeLocator":
        return self

    def count(self) -> int:
        return self._count

    def is_visible(self) -> bool:
        return self._visible

    def bounding_box(self) -> Optional[Dict[str, float]]:
        return self._box

    def click(self, **_kw: Any) -> None:
        self.clicks += 1


class _FakeFrameElem:
    def __init__(
        self,
        box: Optional[Dict[str, float]],
        *,
        visible: bool = True,
        meta: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._box = box
        self._visible = visible
        self._meta = meta

    def bounding_box(self) -> Optional[Dict[str, float]]:
        return self._box

    def is_visible(self) -> bool:
        return self._visible

    def evaluate(self, _js: str) -> Any:
        return self._meta


class _FakeFrame:
    def __init__(
        self,
        url: str,
        frame_elem: _FakeFrameElem,
        inner_loc: Optional[_FakeLocator] = None,
    ) -> None:
        self.url = url
        self._frame_elem = frame_elem
        self._inner_loc = inner_loc or _FakeLocator(0)

    def frame_element(self) -> _FakeFrameElem:
        return self._frame_elem

    def locator(self, _sel: str) -> _FakeLocator:
        return self._inner_loc


class _FakeMouse:
    def __init__(self, on_click: Any = None) -> None:
        self.clicks: List[tuple[float, float]] = []
        self._on_click = on_click

    def move(self, x: float, y: float, steps: int = 1) -> None:
        return None

    def click(self, x: float, y: float) -> None:
        self.clicks.append((x, y))
        if callable(self._on_click):
            self._on_click(x, y)

    def wheel(self, _dx: float, _dy: float) -> None:
        return None


class _FakePage:
    def __init__(
        self,
        *,
        url: str = "https://example.com/sign-up",
        frames: Optional[List[_FakeFrame]] = None,
        token_fn: Any = None,
        hit_fn: Any = None,
        on_click: Any = None,
    ) -> None:
        self.url = url
        self.frames = frames or []
        self._token_fn = token_fn
        self._hit_fn = hit_fn
        self.mouse = _FakeMouse(on_click=on_click)
        self._closed = False

    def is_closed(self) -> bool:
        return self._closed

    def locator(self, _sel: str) -> _FakeLocator:
        return _FakeLocator(0)

    def evaluate(self, js: str, arg: Any = None) -> Any:
        if "elementFromPoint" in js:
            return self._hit_fn(arg) if callable(self._hit_fn) else None
        if "turnstile" in js or "recaptcha" in js:
            return self._token_fn(js) if callable(self._token_fn) else None
        return None


def test_pilot_reexports_solver_captcha_helpers() -> None:
    assert pilot.auto_solve_turnstile_or_recaptcha is solver.auto_solve_turnstile_or_recaptcha
    assert pilot.cf_token_present is solver.cf_token_present
    assert pilot.cf_solved is solver.cf_solved


def test_captcha_blocks_invisible_recaptcha_zero_box_hidden_and_oauth_buttons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = {"t": 100.0}
    monkeypatch.setattr(solver.time, "time", lambda: now["t"])
    monkeypatch.setattr(solver.time, "sleep", lambda dt: now.__setitem__("t", now["t"] + dt))

    # Helper assertions for all invisible reCAPTCHA patterns & OAuth keywords
    assert solver._is_invisible_recaptcha_frame("https://www.google.com/recaptcha/api2/anchor?size=invisible") is True
    assert solver._is_invisible_recaptcha_frame("https://www.google.com/recaptcha/api2/bframe?hl=en") is True
    assert solver._is_invisible_recaptcha_frame("https://www.google.com/recaptcha/enterprise/clr") is True
    assert solver._is_invisible_recaptcha_frame("https://www.google.com/recaptcha/api2/anchor?size=normal") is False

    for kw_label in ("Continue with GitHub", "Sign in with Google", "Microsoft Account", "Sign in with Apple", "OAuth SSO"):
        assert solver._looks_like_oauth_label(kw_label, is_captcha_iframe=False) is not None
    # Genuine Google reCAPTCHA iframe is allowed
    assert solver._looks_like_oauth_label("Google reCAPTCHA", is_captcha_iframe=True) is None

    frames = [
        _FakeFrame(
            "https://www.google.com/recaptcha/api2/anchor?ar=1&k=abc&size=invisible",
            _FakeFrameElem({"x": 10, "y": 40, "width": 256, "height": 60}),
        ),
        _FakeFrame(
            "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/turnstile",
            _FakeFrameElem({"x": 10, "y": 20, "width": 0, "height": 0}),
        ),
        _FakeFrame(
            "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/turnstile",
            _FakeFrameElem({"x": 10, "y": 20, "width": 5, "height": 5}),
        ),
        _FakeFrame(
            "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/turnstile",
            _FakeFrameElem(
                {"x": 10, "y": 20, "width": 300, "height": 65},
                meta={"hidden": True, "width": 300, "height": 65, "isCaptchaIframe": True, "labelText": ""},
            ),
        ),
        _FakeFrame(
            "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/turnstile",
            _FakeFrameElem({"x": 10, "y": 50, "width": 300, "height": 60}),
        ),
    ]
    page = _FakePage(
        frames=frames,
        hit_fn=lambda _pt: {
            "found": True,
            "tag": "button",
            "isCaptchaIframe": False,
            "isInteractive": True,
            "width": 280,
            "height": 42,
            "labelText": "Continue with GitHub",
        },
    )
    assert solver.auto_solve_turnstile_or_recaptcha(page, max_wait=3) is None
    assert page.mouse.clicks == []


def test_captcha_supports_custom_turnstile_token_fields() -> None:
    assert 'input[name="turnstile-token"]' in solver._READ_CAPTCHA_TOKEN_JS
    assert 'input[name*="turnstile"]' in solver._READ_CAPTCHA_TOKEN_JS
    assert 'input[name="cf-turnstile-response"]' in solver._READ_CAPTCHA_TOKEN_JS
    assert 'input[name="g-recaptcha-response"]' in solver._READ_CAPTCHA_TOKEN_JS
    assert "site[_-]?key" in solver._READ_CAPTCHA_TOKEN_JS
    assert 'input[name="turnstile-token"]' in solver._READ_TURNSTILE_ONLY_JS

    custom_tok = "0.custom_turnstile_token_value_1234567890abcdef"
    page = _FakePage(
        token_fn=lambda js: (
            {"type": "cf", "token": custom_tok, "name": "turnstile-token"}
            if "groups" in js
            else custom_tok
        )
    )
    assert solver.cf_token_present(page) is True
    assert solver.auto_solve_turnstile_or_recaptcha(page, max_wait=5) == custom_tok
    assert page.mouse.clicks == []


def test_captcha_enforces_5s_click_cooldown_during_pow(monkeypatch: pytest.MonkeyPatch) -> None:
    now = {"t": 1000.0}
    monkeypatch.setattr(solver.time, "time", lambda: now["t"])
    monkeypatch.setattr(solver.time, "sleep", lambda dt: now.__setitem__("t", now["t"] + dt))

    solved_tok = "0.solved_after_pow_delay_1234567890abcdef"

    def _token_after_3_5s(js: str) -> Any:
        if now["t"] - 1000.0 >= 3.5:
            return {"type": "cf", "token": solved_tok, "name": "cf-turnstile-response"} if "groups" in js else solved_tok
        return None

    cf_frame = _FakeFrame(
        "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/turnstile",
        _FakeFrameElem(
            {"x": 120.0, "y": 240.0, "width": 300.0, "height": 65.0},
            visible=True,
            meta={"hidden": False, "width": 300, "height": 65, "isCaptchaIframe": True, "labelText": "Widget"},
        ),
    )
    page = _FakePage(
        frames=[cf_frame],
        token_fn=_token_after_3_5s,
        hit_fn=lambda _pt: {
            "found": True,
            "tag": "iframe",
            "isCaptchaIframe": True,
            "isInteractive": False,
            "width": 300,
            "height": 65,
            "labelText": "Cloudflare Turnstile",
        },
    )
    got = solver.auto_solve_turnstile_or_recaptcha(page, max_wait=15)
    assert got == solved_tok
    assert len(page.mouse.clicks) == 1


@pytest.mark.parametrize(
    "oauth_url",
    [
        "https://github.com/login?client_id=abc",
        "https://accounts.google.com/o/oauth2/v2/auth?client_id=xyz",
        "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        "https://appleid.apple.com/auth/authorize?client_id=foo",
    ],
)
def test_captcha_aborts_immediately_on_preexisting_oauth_redirect(
    monkeypatch: pytest.MonkeyPatch,
    oauth_url: str,
) -> None:
    logs: List[str] = []
    monkeypatch.setattr(solver, "_captcha_log", logs.append)

    t0 = time.perf_counter()
    page = _FakePage(url=oauth_url)
    res = solver.auto_solve_turnstile_or_recaptcha(page, max_wait=30)
    assert res is None
    assert (time.perf_counter() - t0) < 0.5
    assert any("OAuth 跳转" in ln for ln in logs)


def test_captcha_aborts_immediately_when_click_triggers_oauth_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = {"t": 500.0}
    monkeypatch.setattr(solver.time, "time", lambda: now["t"])
    monkeypatch.setattr(solver.time, "sleep", lambda dt: now.__setitem__("t", now["t"] + dt))
    logs: List[str] = []
    monkeypatch.setattr(solver, "_captcha_log", logs.append)

    cf_frame = _FakeFrame(
        "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/turnstile",
        _FakeFrameElem({"x": 100.0, "y": 200.0, "width": 300.0, "height": 65.0}),
    )
    holder: Dict[str, _FakePage] = {}

    def _trigger_redirect(_x: float, _y: float) -> None:
        holder["p"].url = "https://github.com/login/oauth/authorize?client_id=123"

    page = _FakePage(
        frames=[cf_frame],
        hit_fn=lambda _pt: {
            "found": True,
            "tag": "iframe",
            "isCaptchaIframe": True,
            "isInteractive": False,
            "width": 300,
            "height": 65,
            "labelText": "",
        },
        on_click=_trigger_redirect,
    )
    holder["p"] = page

    res = solver.auto_solve_turnstile_or_recaptcha(page, max_wait=30)
    assert res is None
    assert (now["t"] - 500.0) <= 1.5
    assert any("github.com/login" in ln for ln in logs)
