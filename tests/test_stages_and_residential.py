"""开源版：阶段耗时（stages）+ 住宅硬过滤（runner）。"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import stages as st  # noqa: E402
from core.runner import _select_runtime_entries  # noqa: E402


# ---------------- stages ----------------


def test_stage_timer_accumulates_and_snapshots(monkeypatch):
    """用受控时钟断言精确累加，不依赖真实 sleep 精度。

    CI（windows-latest / 3.12）实测 `time.sleep(0.01)` 两次只累计到 15ms，
    原断言 `>= 20` 会随机红——计时逻辑本身没问题，是断言口径不该依赖墙钟精度。
    """
    ticks = iter([1000.000, 1000.012, 1000.020, 1000.045])  # 12ms + 25ms

    def _mono():
        return next(ticks)

    monkeypatch.setattr(st.time, "monotonic", _mono)
    st.begin_stage_collector()
    with st.stage_timer("attempt"):
        pass
    with st.stage_timer("attempt"):
        pass
    snap = st.snapshot_stage_ms()
    st.clear_stage_collector()
    assert snap["attempt"] == 37, f"同名阶段必须精确累加，实际 {snap}"


def test_stage_timer_records_on_exception():
    st.begin_stage_collector()
    try:
        with st.stage_timer("wait_mail"):
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    snap = st.snapshot_stage_ms()
    st.clear_stage_collector()
    assert "wait_mail" in snap, "异常路径也必须记账"


def test_stage_collector_is_thread_isolated():
    results = {}

    def worker(name: str) -> None:
        st.begin_stage_collector()
        st.mark_stage("attempt", 10)
        results[name] = st.snapshot_stage_ms()
        st.clear_stage_collector()

    t1 = threading.Thread(target=worker, args=("a",))
    t2 = threading.Thread(target=worker, args=("b",))
    t1.start(); t2.start(); t1.join(); t2.join()
    assert results["a"] == results["b"] == {"attempt": 10}


def test_record_metric_appends_jsonl(tmp_path):
    entry = st.record_metric(
        tmp_path, site="demo", email="a@x.com", ok=True, duration_s=12.3,
        stage_ms={"attempt": 11000, "wait_mail": 3000}, reason="",
    )
    assert entry["ok"] is True and entry["stage_ms"]["wait_mail"] == 3000
    rows = [json.loads(x) for x in (tmp_path / "metrics.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1 and rows[0]["email"] == "a@x.com"


def test_record_metric_never_raises_on_bad_dir(tmp_path):
    bad = tmp_path / "file_not_dir"
    bad.write_text("x", encoding="utf-8")
    entry = st.record_metric(bad, site="s", email="e", ok=False)
    assert entry["ok"] is False, "落盘失败也必须正常返回，不能阻断跑号"


# ---------------- residential filter ----------------


def test_residential_only_filters_datacenter():
    entries = [
        {"id": 1, "residential": False, "kind": "http"},
        {"id": 2, "residential": True, "kind": "http"},
    ]
    out = _select_runtime_entries(entries, residential_only=True)
    assert [e["id"] for e in out] == [2]


def test_residential_only_accepts_gateway_kind():
    entries = [{"id": 3, "residential": False, "kind": "residential_gateway"}]
    assert [e["id"] for e in _select_runtime_entries(entries, residential_only=True)] == [3]


def test_residential_only_raises_when_none():
    entries = [{"id": 4, "residential": False, "kind": "http"}]
    try:
        _select_runtime_entries(entries, residential_only=True)
    except RuntimeError as exc:
        assert "住宅" in str(exc)
    else:
        raise AssertionError("没有住宅条目时必须报错，不能静默退回机房")


def test_default_keeps_all_entries():
    entries = [{"id": 5, "residential": False}]
    assert _select_runtime_entries(entries) == entries
