"""同参数重复失败熔断器（Failure Guard）。

解决的问题：Agent 会把同一个工具、同一组参数反复重试（改版后页面没变、出口被限流、
选择器写错），每次都消耗一次 IP 与等待时间，形成"死循环烧号"。

判定：同一 `(tool, canonical_args)` 在 `window_s` 窗口内失败达到 `threshold` 次 → 熔断，
调用方应换打法（改参数/换出口/换站）而不是继续重试。

与母港/PRO 同源实现（三端共享同一份语义，阈值与窗口一致）：
不复制其代码，分类只认"成功/失败"，不含 HTTP 语义；阈值与窗口可配，默认 3 次 / 30 分钟。
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any


def canonical_args(arguments: dict[str, Any] | None) -> str:
    """参数的规范化字节串：键序无关、首尾空白无关，避免"同一次调用换个键序"绕过熔断。"""
    def _norm(v: Any) -> Any:
        if isinstance(v, str):
            return v.strip()
        if isinstance(v, dict):
            return {str(k): _norm(val) for k, val in sorted(v.items(), key=lambda kv: str(kv[0]))}
        if isinstance(v, (list, tuple)):
            return [_norm(x) for x in v]
        return v

    try:
        return json.dumps(_norm(arguments or {}), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError):
        return repr(arguments)


def fingerprint(tool: str, arguments: dict[str, Any] | None, salt: str = "") -> str:
    """指纹 = 工具 + 规范化参数 + （可选）代码/台账指纹。

    salt 由调用方注入：母港用 `_compute_tool_call_sig`（已含入口脚本与 config.json 的 sha），
    这样「改了脚本再跑同一参数」不会被误熔断——这正是复审抓到的 P0。
    """
    raw = f"{str(tool or '').strip()}|{canonical_args(arguments)}|{str(salt or '')}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


@dataclass
class GuardEntry:
    tool: str = ""
    failures: list[float] = field(default_factory=list)
    last_error: str = ""

    def prune(self, now: float, window_s: float) -> None:
        cutoff = now - max(1.0, float(window_s))
        self.failures = [t for t in self.failures if t >= cutoff]


class RepeatFailureGuard:
    """线程安全的重复失败熔断器。"""

    def __init__(self, *, threshold: int = 3, window_s: float = 1800.0) -> None:
        self.threshold = max(1, int(threshold))
        self.window_s = max(1.0, float(window_s))
        self._entries: dict[str, GuardEntry] = {}
        self._lock = threading.RLock()

    def _now(self) -> float:
        return time.time()

    def check(self, tool: str, arguments: dict[str, Any] | None, *, salt: str = "") -> dict[str, Any]:
        """执行前检查：返回 {tripped, count, message}；未熔断时 tripped=False。"""
        fp = fingerprint(tool, arguments, salt)
        now = self._now()
        with self._lock:
            entry = self._entries.get(fp)
            if entry is None:
                return {"tripped": False, "count": 0, "message": ""}
            entry.prune(now, self.window_s)
            count = len(entry.failures)
            if count < self.threshold:
                return {"tripped": False, "count": count, "message": ""}
            minutes = int(round(self.window_s / 60.0))
            return {
                "tripped": True,
                "count": count,
                "message": (
                    f"[熔断] 工具 {tool} 用同一组参数在 {minutes} 分钟内已失败 {count} 次"
                    f"（最近一次原因：{entry.last_error or '未知'}）。"
                    "请换个打法再试：改参数、换出口 IP、或换目标站；不要原样重试。"
                ),
            }

    def observe(
        self,
        tool: str,
        arguments: dict[str, Any] | None,
        *,
        ok: bool,
        output: str = "",
        salt: str = "",
    ) -> dict[str, Any]:
        """执行后记账：成功即清零该指纹，失败累计。返回当前计数与是否熔断。"""
        fp = fingerprint(tool, arguments, salt)
        now = self._now()
        with self._lock:
            entry = self._entries.setdefault(fp, GuardEntry(tool=str(tool or "")))
            entry.prune(now, self.window_s)
            if ok:
                entry.failures.clear()
                entry.last_error = ""
            else:
                entry.failures.append(now)
                entry.last_error = str(output or "")[:160]
            count = len(entry.failures)
            if not entry.failures:
                self._entries.pop(fp, None)
            return {"count": count, "tripped": count >= self.threshold, "fingerprint": fp}

    def reset(self, tool: str = "", arguments: dict[str, Any] | None = None) -> int:
        """清零：给了 tool+args 只清该指纹，否则清全部。返回清理条数。"""
        with self._lock:
            if tool:
                fp = fingerprint(tool, arguments)
                return 1 if self._entries.pop(fp, None) is not None else 0
            n = len(self._entries)
            self._entries.clear()
            return n

    def summary(self) -> list[dict[str, Any]]:
        now = self._now()
        with self._lock:
            out = []
            for fp, entry in self._entries.items():
                entry.prune(now, self.window_s)
                if not entry.failures:
                    continue
                out.append(
                    {
                        "fingerprint": fp,
                        "tool": entry.tool,
                        "count": len(entry.failures),
                        "tripped": len(entry.failures) >= self.threshold,
                        "last_error": entry.last_error,
                    }
                )
            return sorted(out, key=lambda r: r["count"], reverse=True)
