"""开源版：工具熔断接线（含代码指纹）与批次摘要。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import core.ai_agent as agent  # noqa: E402
from core import run_summary as rs  # noqa: E402


# ---------------- 熔断接线 ----------------


def _install_fake_exec(monkeypatch, result=None):
    calls = {"n": 0}
    payload = result or {"ok": False, "error": "boom: 页面结构变了"}

    def _fake(name, args, session, stop_ev=None):
        calls["n"] += 1
        return dict(payload)

    monkeypatch.setattr(agent, "_execute_tool_call", _fake)
    monkeypatch.setattr(agent, "_FAILURE_GUARD", None)
    return calls


def _run(monkeypatch, name="run_adapter_once", args=None, times=3):
    out = []
    for _ in range(times):
        out.append(agent._execute_tool_call_guarded(name, args or {"adapter": "demo"}, SimpleNamespace()))
    return out


def test_trips_after_threshold_and_stops_executing(monkeypatch):
    calls = _install_fake_exec(monkeypatch)
    monkeypatch.delenv("REGISTER_FAILURE_GUARD", raising=False)
    res = _run(monkeypatch, times=4)
    assert res[0]["ok"] is False and res[1]["ok"] is False
    assert res[3].get("tripped") is True and "熔断" in res[3]["error"]
    assert calls["n"] == 3, "熔断后不得再执行工具"


def test_env_switch_disables_guard(monkeypatch):
    calls = _install_fake_exec(monkeypatch)
    monkeypatch.setenv("REGISTER_FAILURE_GUARD", "0")
    _run(monkeypatch, times=4)
    assert calls["n"] == 4, "关闭后应原样透传"


def test_code_change_resets_counting(monkeypatch, tmp_path):
    sites = tmp_path / "sites"
    sites.mkdir()
    entry = sites / "demo.py"
    entry.write_text("# v1\n", encoding="utf-8")
    monkeypatch.setattr(agent, "SITES_DIR", sites)
    _install_fake_exec(monkeypatch)
    monkeypatch.delenv("REGISTER_FAILURE_GUARD", raising=False)

    _run(monkeypatch, times=3)  # 连败 3 次 → 熔断
    entry.write_text("# v2 fixed\n", encoding="utf-8")
    res = agent._execute_tool_call_guarded("run_adapter_once", {"adapter": "demo"}, SimpleNamespace())
    assert res.get("tripped") is not True, "代码已改（salt 变），必须重新计数"


def test_success_resets(monkeypatch):
    calls = {"n": 0}

    def _flip(name, args, session, stop_ev=None):
        calls["n"] += 1
        return {"ok": calls["n"] % 2 == 1}

    monkeypatch.setattr(agent, "_execute_tool_call", _flip)
    monkeypatch.setattr(agent, "_FAILURE_GUARD", None)
    monkeypatch.delenv("REGISTER_FAILURE_GUARD", raising=False)
    for _ in range(4):
        agent._execute_tool_call_guarded("t", {"x": 1}, SimpleNamespace())
    assert calls["n"] == 4, "成功会清零，不应被熔断"


# ---------------- 批次摘要 ----------------


def _write_metrics(tmp_path: Path, rows: list[dict]) -> Path:
    d = tmp_path / "results"
    d.mkdir(parents=True, exist_ok=True)
    (d / "metrics.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
    )
    return d


def test_summarize_computes_rates_and_wait(tmp_path):
    rows = [
        {"site": "demo", "ok": True, "duration_s": 30, "stage_ms": {"attempt": 25000, "wait_mail": 4000}},
        {"site": "demo", "ok": True, "duration_s": 50, "stage_ms": {"attempt": 40000, "wait_mail": 9000}},
        {"site": "demo", "ok": False, "duration_s": 70, "reason": "no_mail", "stage_ms": {"attempt": 68000}},
        {"site": "other", "ok": False, "duration_s": 10, "reason": "dead"},
    ]
    d = _write_metrics(tmp_path, rows)
    s = rs.summarize(d, site="demo")
    assert s["total"] == 3 and s["ok"] == 2
    assert s["ok_rate"] == 66.7
    assert s["duration_s"]["avg"] == 50.0
    assert s["wait_mail_s"]["n"] == 2
    assert s["wait_mail_s"]["p95_ok"] >= 8.0
    assert s["fail_reasons"][0][0] == "no_mail"
    assert s["has_stage_data"] is True


def test_summarize_without_metrics_is_safe(tmp_path):
    s = rs.summarize(tmp_path / "nope")
    assert s["total"] == 0 and s["ok_rate"] == 0.0 and s["has_stage_data"] is False


def test_record_appends_summary_and_logs(tmp_path):
    _write_metrics(tmp_path, [{"site": "demo", "ok": False, "duration_s": 12, "reason": "no_mail"}])
    logs: list[tuple[str, str]] = []
    s = rs.record(tmp_path / "results", site="demo", log=lambda lv, msg: logs.append((lv, msg)))
    assert s["total"] == 1
    rows = [
        json.loads(x)
        for x in (tmp_path / "results" / "batch_summary.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(rows) == 1 and rows[0]["site"] == "demo"
    assert logs and "批次体检" in logs[0][1]


def test_format_line_mentions_missing_wait_data():
    line = rs.format_line({"total": 3, "ok": 0, "ok_rate": 0.0, "duration_s": {"avg": 20, "p95": 25},
                           "wait_mail_s": {}, "fail_reasons": [("no_mail", 3)], "has_stage_data": False})
    assert "无 wait_mail 数据" in line
