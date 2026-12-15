"""批次摘要（开源版"轻复利"）：跑完自动出一份可对比的批次体检。

为什么开源版需要它：
- 用户跑完只看到"成功 N 个"，但不知道**同样的站今天比昨天快还是慢**、
  `wait_mail` 是不是变长了、失败是不是全集中在一种原因；
- 把每次批次摘要 append 到 `results/batch_summary.jsonl`，就有了可对比的历史。

不做的事：不改文档、不打标签、不写战例——那些需要人/AI 判断，留给上层。
"""

from __future__ import annotations

import json
import statistics
import time
from pathlib import Path
from typing import Any, Callable


def _pct(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))
    return s[idx]


def summarize(output_dir: str | Path, *, site: str = "", since_ts: str = "") -> dict[str, Any]:
    """汇总 metrics.jsonl（可按站点与时间前缀过滤）→ 成号率 / 耗时 / wait_mail / 失败分布。"""
    path = Path(str(output_dir or "results")) / "metrics.jsonl"
    rows: list[dict[str, Any]] = []
    try:
        if path.is_file():
            for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    rows.append(rec)
    except OSError:
        rows = []

    if site:
        rows = [r for r in rows if str(r.get("site") or "") == site]
    if since_ts:
        rows = [r for r in rows if str(r.get("ts") or "").startswith(since_ts)]

    total = len(rows)
    ok_rows = [r for r in rows if r.get("ok")]
    durs = [float(r.get("duration_s") or 0.0) for r in rows if r.get("duration_s")]
    waits_all: list[float] = []
    waits_ok: list[float] = []
    for r in rows:
        sm = r.get("stage_ms")
        if not isinstance(sm, dict):
            continue
        try:
            w = float(sm.get("wait_mail")) / 1000.0
        except (TypeError, ValueError):
            continue
        if w <= 0:
            continue
        waits_all.append(w)
        if r.get("ok"):
            waits_ok.append(w)

    reasons: dict[str, int] = {}
    for r in rows:
        if r.get("ok"):
            continue
        key = str(r.get("reason") or "unknown")[:40]
        reasons[key] = reasons.get(key, 0) + 1
    top_reasons = sorted(reasons.items(), key=lambda kv: kv[1], reverse=True)[:5]

    summary = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "site": site,
        "total": total,
        "ok": len(ok_rows),
        "ok_rate": round(len(ok_rows) / total * 100.0, 1) if total else 0.0,
        "duration_s": {
            "avg": round(statistics.fmean(durs), 1) if durs else 0.0,
            "p50": round(_pct(durs, 0.5), 1) if durs else 0.0,
            "p95": round(_pct(durs, 0.95), 1) if durs else 0.0,
        },
        "wait_mail_s": {
            "n": len(waits_all),
            "p50": round(_pct(waits_all, 0.5), 1) if waits_all else 0.0,
            "p95": round(_pct(waits_all, 0.95), 1) if waits_all else 0.0,
            "p95_ok": round(_pct(waits_ok, 0.95), 1) if waits_ok else 0.0,
        },
        "fail_reasons": top_reasons,
        "has_stage_data": bool(waits_all),
    }
    return summary


def format_line(s: dict[str, Any]) -> str:
    d = s.get("duration_s") or {}
    w = s.get("wait_mail_s") or {}
    reasons = ", ".join(f"{k}={v}" for k, v in (s.get("fail_reasons") or [])[:3]) or "无"
    if not s.get("has_stage_data"):
        return (f"批次体检: {s.get('total', 0)} 单 / 成 {s.get('ok', 0)} "
                f"({s.get('ok_rate', 0)}%) | 均耗 {d.get('avg', 0)}s p95 {d.get('p95', 0)}s "
                f"| 失败: {reasons} | 无 wait_mail 数据（失败多发生在收信前）")
    return (f"批次体检: {s.get('total', 0)} 单 / 成 {s.get('ok', 0)} ({s.get('ok_rate', 0)}%) "
            f"| 均耗 {d.get('avg', 0)}s p95 {d.get('p95', 0)}s "
            f"| wait_mail p95={w.get('p95', 0)}s 成功号 p95={w.get('p95_ok', 0)}s "
            f"| 失败: {reasons}")


def record(
    output_dir: str | Path,
    *,
    site: str = "",
    since_ts: str = "",
    log: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """汇总 + 追加 `results/batch_summary.jsonl`（失败不阻断）。"""
    s = summarize(output_dir, site=site, since_ts=since_ts)
    try:
        p = Path(str(output_dir or "results")) / "batch_summary.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(s, ensure_ascii=False) + "\n")
    except Exception:
        pass
    if callable(log):
        try:
            log("info", format_line(s))
        except Exception:
            pass
    return s
