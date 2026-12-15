"""开源版开发期权限：受控写入 / 台账追加 / 会话直读 / 白名单命令。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import dev_tools as dt  # noqa: E402


@pytest.fixture()
def fake_root(tmp_path, monkeypatch):
    monkeypatch.setattr(dt, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(dt, "RESULTS_DIR", tmp_path / "results")
    monkeypatch.setattr(dt, "AGENT_SESSIONS_DIR", tmp_path / "results" / "agent_sessions")
    for d in ("core", "docs", "scripts", "tests", "scratch", ".github/workflows", "bin", "results"):
        (tmp_path / d).mkdir(parents=True, exist_ok=True)
    return tmp_path


def test_write_core_file_accepts_allowed_and_backs_up(fake_root):
    target = fake_root / "core" / "demo.py"
    target.write_text("old = 1\n", encoding="utf-8")
    res = dt.write_core_file("core/demo.py", "new = 2\n")
    assert res["ok"] is True and target.read_text(encoding="utf-8") == "new = 2\n"
    assert (fake_root / "core" / "demo.py.bak").read_text(encoding="utf-8") == "old = 1\n"


def test_write_rejects_bad_syntax(fake_root):
    res = dt.write_core_file("core/bad.py", "def broken(:\n")
    assert res["ok"] is False and "语法错误" in res["error"]


@pytest.mark.parametrize("path", ["data/x.json", "results/accounts.txt", "core/ai_agent.py", "config.json", "unknown/x.py"])
def test_write_blocks_sensitive_paths(fake_root, path):
    with pytest.raises(ValueError):
        dt.write_core_file(path, "x = 1\n")


def test_patch_requires_unique_match(fake_root):
    (fake_root / "core" / "d.py").write_text("a = 1\na = 1\n", encoding="utf-8")
    miss = dt.patch_core_file("core/d.py", "a = 1", "a = 2")
    assert miss["ok"] is False and "命中" in miss["error"]
    ok = dt.patch_core_file("core/d.py", "a = 1", "a = 2", replace_all=True)
    assert ok["ok"] is True


def test_patch_rejects_syntax_breaking_change(fake_root):
    (fake_root / "core" / "p.py").write_text("x = 1\n", encoding="utf-8")
    res = dt.patch_core_file("core/p.py", "x = 1", "x = (")
    assert res["ok"] is False and "语法" in res["error"]


def test_append_ledger_dedupes(fake_root):
    res = dt.append_ledger("results/accounts.txt", ["a@x.com----k1", "a@x.com----k1", "b@x.com----k2"])
    assert res["appended"] == 2 and res["skipped_duplicates"] == 1
    again = dt.append_ledger("results/accounts.txt", ["a@x.com----k1"])
    assert again["appended"] == 0


@pytest.mark.parametrize("path", ["core/x.txt", "results/x.db", "../outside.txt"])
def test_append_ledger_blocks(fake_root, path):
    with pytest.raises(ValueError):
        dt.append_ledger(path, ["x"])


def test_read_transcript_paging(fake_root):
    sess_dir = fake_root / "results" / "agent_sessions"
    sess_dir.mkdir(parents=True, exist_ok=True)
    msgs = [{"role": "user", "ts": f"t{i}", "content": f"msg{i}"} for i in range(5)]
    (sess_dir / "sess-abc1.json").write_text(json.dumps({"title": "会话", "status": "done", "messages": msgs}), encoding="utf-8")
    page = dt.read_transcript("sess-abc1", offset=0, limit=2)
    assert page["total"] == 5 and page["returned"] == 2 and page["next_offset"] == 2
    kw = dt.read_transcript("sess-abc1", keyword="msg3")
    assert kw["total"] == 1


def test_read_transcript_rejects_bad_id(fake_root):
    with pytest.raises(ValueError):
        dt.read_transcript("../../etc/passwd")


@pytest.mark.parametrize("cmd", ["git push origin main", "git clean -fdx", "rm -rf core", "pytest a | tee x"])
def test_dev_command_blocked(cmd):
    with pytest.raises(ValueError):
        dt.parse_dev_command(cmd)


def test_dev_command_runs_python(fake_root):
    res = dt.run_dev_command("python -c \"print('ok')\"", timeout_sec=60)
    assert res["ok"] is True and "ok" in res["stdout_tail"]


def test_tools_registered():
    from core.ai_agent import TOOL_SCHEMAS

    names = {t["function"]["name"] for t in TOOL_SCHEMAS}
    assert {"write_core_file", "patch_core_file", "append_ledger", "read_session_transcript", "run_dev_command"} <= names
