"""同参数重复失败熔断（开源版）：阈值、窗口、参数独立性、代码指纹。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import failure_guard as fg  # noqa: E402


def test_three_failures_trip():
    g = fg.RepeatFailureGuard(threshold=3, window_s=1800)
    for _ in range(3):
        g.observe("run_adapter", {"site": "a"}, ok=False, output="timeout")
    v = g.check("run_adapter", {"site": "a"})
    assert v["tripped"] is True
    assert "换个打法" in v["message"]


def test_success_resets():
    g = fg.RepeatFailureGuard(threshold=2, window_s=1800)
    g.observe("t", {"x": 1}, ok=False)
    g.observe("t", {"x": 1}, ok=True)
    assert g.check("t", {"x": 1})["tripped"] is False
    assert g.summary() == []


def test_different_args_independent():
    g = fg.RepeatFailureGuard(threshold=2, window_s=1800)
    g.observe("run_adapter", {"site": "a"}, ok=False)
    g.observe("run_adapter", {"site": "a"}, ok=False)
    assert g.check("run_adapter", {"site": "a"})["tripped"] is True
    assert g.check("run_adapter", {"site": "b"})["tripped"] is False


def test_key_order_does_not_bypass():
    g = fg.RepeatFailureGuard(threshold=2, window_s=1800)
    g.observe("t", {"a": 1, "b": 2}, ok=False)
    g.observe("t", {"b": 2, "a": 1}, ok=False)
    assert g.check("t", {"a": 1, "b": 2})["tripped"] is True


def test_code_salt_resets_counting(monkeypatch):
    """改完脚本（salt 变）后同参数重跑不能被误熔断。"""
    g = fg.RepeatFailureGuard(threshold=2, window_s=1800)
    g.observe("run_adapter", {"site": "a"}, ok=False, salt="code:v1")
    g.observe("run_adapter", {"site": "a"}, ok=False, salt="code:v1")
    assert g.check("run_adapter", {"site": "a"}, salt="code:v1")["tripped"] is True
    assert g.check("run_adapter", {"site": "a"}, salt="code:v2")["tripped"] is False


def test_window_expiry(monkeypatch):
    g = fg.RepeatFailureGuard(threshold=2, window_s=60)
    clock = {"now": 1000.0}
    monkeypatch.setattr(fg.time, "time", lambda: clock["now"])
    g.observe("t", {"x": 1}, ok=False)
    clock["now"] += 120.0
    g.observe("t", {"x": 1}, ok=False)
    assert g.check("t", {"x": 1})["tripped"] is False
