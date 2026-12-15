"""轻量阶段耗时（开源版）：只做三件事，不引整套遥测。

- 线程隔离收集：一次账号处理 = 一个 collector；
- `stage_timer(name)`：任意层级就地计时（异常也记账）；
- `record_metric(...)`：把单号结果 + 阶段耗时 append 到 `results/metrics.jsonl`。

为什么开源版也需要它：用户遇到"失败号每次都等满窗口"时无从判断，
把 `wait_mail` 与整号耗时落盘后才能一眼看出「是邮件慢，还是根本走早失败了」。
"""

from __future__ import annotations

import json
import math
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

_TLS = threading.local()


def begin_stage_collector() -> None:
    _TLS.stages = {}


def clear_stage_collector() -> None:
    _TLS.stages = None


def mark_stage(name: str, duration_ms: float) -> None:
    try:
        key = str(name or "").strip()[:48]
        if not key:
            return
        val = float(duration_ms)
        if not math.isfinite(val) or val < 0:
            return
        stages = getattr(_TLS, "stages", None)
        if not isinstance(stages, dict):
            stages = {}
            _TLS.stages = stages
        stages[key] = float(stages.get(key, 0.0)) + val
    except Exception:
        pass


def snapshot_stage_ms() -> dict[str, int]:
    try:
        stages = getattr(_TLS, "stages", None)
        if not isinstance(stages, dict):
            return {}
        out: dict[str, int] = {}
        for k, v in stages.items():
            try:
                fv = float(v)
            except (TypeError, ValueError):
                continue
            if math.isfinite(fv) and fv >= 0:
                out[str(k)[:48]] = int(round(fv))
        return out
    except Exception:
        return {}


@contextmanager
def stage_timer(name: str) -> Iterator[None]:
    """就地计时：即使内部抛异常也记账；同名嵌套只计最外层，避免重复叠加。"""
    key = str(name or "").strip()[:48]
    t0 = time.monotonic()
    depth = getattr(_TLS, "depth", None)
    if not isinstance(depth, dict):
        depth = {}
        _TLS.depth = depth
    outer = False
    if key:
        outer = depth.get(key, 0) == 0
        depth[key] = depth.get(key, 0) + 1
    try:
        yield
    finally:
        if key:
            depth[key] = max(0, depth.get(key, 1) - 1)
            if outer:
                mark_stage(key, (time.monotonic() - t0) * 1000.0)


def record_metric(
    output_dir: str | Path,
    *,
    site: str = "",
    email: str = "",
    ok: bool = False,
    duration_s: float = 0.0,
    stage_ms: dict[str, int] | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """把单号结果 + 阶段耗时原子追加到 `<output_dir>/metrics.jsonl`；失败不阻断跑号。"""
    entry: dict[str, Any] = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "site": str(site or ""),
        "email": str(email or ""),
        "ok": bool(ok),
        "duration_s": round(max(0.0, float(duration_s or 0.0)), 2),
        "reason": str(reason or "")[:120],
    }
    if stage_ms:
        entry["stage_ms"] = {str(k)[:48]: int(v) for k, v in stage_ms.items() if isinstance(v, (int, float))}
    try:
        p = Path(str(output_dir or "results")) / "metrics.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            f.flush()
    except Exception:
        pass
    return entry
