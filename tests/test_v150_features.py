"""v1.5.0 Community Edition feature & contract regression tests (100% offline)."""

from __future__ import annotations

import http.client
import json
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import core
import core.ai_agent as ai_agent
from core.inspector import classify_captcha_visibility, classify_route_advice
from core.solver import build_solver_proxy_fields, public_ip_of_host, resolve_public_upstream
import web.server as web_server


def test_version_is_150() -> None:
    # 版本号随发布推进（v1.5.x 系列）；这里锁「1.5 线」而不是某个补丁号，
    # 避免每次发补丁版都要改测试（行为契约由其余用例保证）。
    assert core.__version__.startswith("1.5.")


def test_community_agent_session_archive_tags_fork_and_rewind(monkeypatch, tmp_path: Path) -> None:
    sess_dir = tmp_path / "agent_sessions"
    monkeypatch.setattr(ai_agent, "AGENT_SESSIONS_DIR", sess_dir)

    mgr = ai_agent.SingleAgentManager()
    s1 = mgr.create_session(title="站点 Alpha", target_url="https://alpha.example.com")
    s2 = mgr.create_session(title="站点 Beta", target_url="https://beta.example.com")
    s1.messages = [
        {"role": "user", "content": "第一轮分析"},
        {"role": "assistant", "content": "开始探测", "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "probe_url", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "tc1", "name": "probe_url", "content": "{}"},
        {"role": "user", "content": "第二轮改写"},
        {"role": "assistant", "content": "完成改写"},
    ]
    s1.events = [
        {"type": "user_msg", "id": "u1", "content": "第一轮分析", "ts": "10:00:00", "seq": 0},
        {"type": "tool_start", "call_id": "tc1", "name": "probe_url", "args": {}, "ts": "10:00:01", "seq": 1},
        {"type": "tool_end", "call_id": "tc1", "name": "probe_url", "ok": True, "result": {}, "ts": "10:00:02", "seq": 2},
        {"type": "assistant_msg", "id": "a1", "content": "开始探测", "ts": "10:00:03", "seq": 3},
        {"type": "user_msg", "id": "u2", "content": "第二轮改写", "ts": "10:01:00", "seq": 4},
        {"type": "assistant_msg", "id": "a2", "content": "完成改写", "ts": "10:01:05", "seq": 5},
    ]
    s1.archived = True
    s1.pinned = True
    s1.tags = ["turnstile", "rest"]
    s1.persist()

    visible = mgr.list_sessions(include_archived=False)
    assert [x["id"] for x in visible] == [s2.id]
    filtered = mgr.list_sessions(query="turnstile", include_archived=True)
    assert [x["id"] for x in filtered] == [s1.id]

    forked = mgr.fork_session(s1.id, message_id="a1", title="分支排查")
    fs = forked["session"]
    assert fs["id"] != s1.id
    assert fs["pinned"] is False
    assert fs["archived"] is False
    assert fs["tags"] == ["turnstile", "rest"]
    assert [ev.get("id") or ev.get("call_id") for ev in fs["events"]] == ["u1", "tc1", "tc1", "a1"]

    rew = mgr.rewind_session(s1.id, message_id="u2")
    assert rew["rewound_text"] == "第二轮改写"
    rs = rew["session"]
    assert [ev.get("id") for ev in rs["events"] if ev.get("type") in ("user_msg", "assistant_msg")] == ["u1", "a1"]


def test_community_http_endpoints_fork_rewind_and_patch(monkeypatch, tmp_path: Path) -> None:
    sess_dir = tmp_path / "http_sessions"
    monkeypatch.setattr(ai_agent, "AGENT_SESSIONS_DIR", sess_dir)

    mgr = ai_agent.SingleAgentManager()
    monkeypatch.setattr(ai_agent, "agent_manager", mgr)
    monkeypatch.setattr(web_server, "agent_manager", mgr)

    s = mgr.create_session(title="HTTP 测试会话")
    s.messages = [
        {"role": "user", "content": "初始输入"},
        {"role": "assistant", "content": "初始输出"},
    ]
    s.events = [
        {"type": "user_msg", "id": "u1", "content": "初始输入", "ts": "10:00:00", "seq": 0},
        {"type": "assistant_msg", "id": "a1", "content": "初始输出", "ts": "10:00:02", "seq": 1},
    ]
    s.persist()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), web_server.LiteRequestHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        def req(method: str, path: str, body: dict | None = None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            headers = {"Content-Type": "application/json"} if body is not None else {}
            conn.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            conn.close()
            return resp.status, json.loads(raw)

        st, d_patch = req("PATCH", f"/api/agent/sessions/{s.id}", {"pinned": True, "archived": False, "tags": ["oauth"]})
        assert st == 200 and d_patch["session"]["pinned"] is True and d_patch["session"]["tags"] == ["oauth"]

        st, d_list = req("GET", "/api/agent/sessions?q=oauth&include_archived=false")
        assert st == 200 and len(d_list["sessions"]) == 1

        st, d_fork = req("POST", f"/api/agent/sessions/{s.id}/fork", {"message_id": "u1"})
        assert st == 200 and d_fork["session"]["id"] != s.id
        assert len(d_fork["session"]["messages"]) == 1

        st, d_rew = req("POST", f"/api/agent/sessions/{s.id}/rewind", {"message_id": "u1"})
        assert st == 200 and d_rew["rewound_text"] == "初始输入"
        assert d_rew["session"]["messages"] == []
    finally:
        srv.shutdown()
        srv.server_close()


def test_community_read_adapter_keyword_and_html_clues(monkeypatch, tmp_path: Path) -> None:
    sites_dir = tmp_path / "sites"
    sites_dir.mkdir(parents=True)
    (sites_dir / "demo_kw.py").write_text("alpha = 1\ntarget_token = 'abc'\nomega = 2\n", encoding="utf-8")
    res_dir = tmp_path / "results"
    (res_dir / "errors" / "case1").mkdir(parents=True)
    (res_dir / "errors" / "case1" / "page.html").write_text(
        "<html><head><title>X</title></head><body><div role='alert'>Invite code required</div><span>Bottom hint</span></body></html>",
        encoding="utf-8",
    )
    monkeypatch.setattr(ai_agent, "SITES_DIR", sites_dir)
    monkeypatch.setattr(ai_agent, "RESULTS_DIR", res_dir)
    monkeypatch.setattr(ai_agent, "FAILED_FILE", res_dir / "failed.txt")

    kw = ai_agent.tool_read_adapter("demo_kw", keyword="target_token")
    assert kw["ok"] is True and kw["match_count"] == 1 and kw["matches"][0]["line"] == 2

    fail_info = ai_agent.tool_read_failures()
    assert fail_info["latest_html_clues"]["page_alerts"] == ["Invite code required"]
    assert "Bottom hint" in fail_info["latest_html_clues"]["visible_text_excerpt"]


def test_community_inspector_and_solver_upstream_helpers() -> None:
    vis = classify_captcha_visibility(
        {"turnstile": ["0x4AAA"], "visibility": {"turnstile": [{"source": "widget", "size": "invisible", "width": 0, "height": 0}]}}
    )
    assert vis["turnstile"]["mode"] == "invisible"

    advice = classify_route_advice(["hCaptcha", "Cloudflare Managed WAF"])
    assert advice["lane"] == "guarded"
    assert advice["captcha_policy"] == "on_demand_check_visibility_first"

    assert public_ip_of_host("8.8.8.8") == "8.8.8.8"
    assert resolve_public_upstream("http://127.0.0.1:7897") is None
    assert build_solver_proxy_fields("http://127.0.0.1:7897") == {}

    up = resolve_public_upstream("http://demo_u:demo_p@1.1.1.1:8080")
    assert up is not None and up["address"] == "1.1.1.1" and up["port"] == "8080"
    fields = build_solver_proxy_fields("http://demo_u:demo_p@1.1.1.1:8080")
    assert fields["proxyType"] == "http" and fields["proxyPort"] == 8080
