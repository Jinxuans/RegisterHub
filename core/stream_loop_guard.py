"""零外部依赖的流式退化循环熔断守卫与瞬断可恢复分类器。

职责：
  1. StreamLoopMonitor：按 thinking / text 双通道增量监控 SSE 分片，
     秒级拦截连续闭合脏标签刷屏、尾窗高频内部标签泄露、尾部精确复读、
     近似循环句、长思考低熵打转与单轮思考硬顶，防止退化模型空烧 65K Token。
  2. strip_degenerate_thinking_tags：清洗同轮内偶发残留的连续内部标签段，
     防止在同轮多步工具链里通过 reasoning_content 二次传染。
  3. is_retryable_stream_error：区分可恢复流式瞬断（408/429/5xx/断流/超时）
     与致命错误（400/401/402/403/404/额度/超窗/风控/人工停止）。
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass

# 连续 >=3 个相邻闭合内部协议标签（如 </parameter></invoke></parameter>）
_BAD_TAG_SPAM_RE = re.compile(
    r"(?:</(?:parameter|invoke|tool_call|tool_calls|function_calls|antml:invoke|antml:parameter|think)>\s*|<\|DSML\|[^>]*>\s*){3,}",
    re.I,
)

# 快速预检是否包含潜在内部协议标签，避免普通纯文本反复跑完整正则
_FAST_TAG_MARKERS = ("</", "<|DSML|", "<|dsml|")

# 尾窗高频内部协议标签阈值（单种标签在 4000 字符尾窗内命中 >= 8 次即熔断）
_HIGH_FREQ_TAGS: tuple[str, ...] = (
    "</parameter>",
    "</invoke>",
    "</tool_call>",
    "</tool_calls>",
    "</function_calls>",
    "</antml:invoke>",
    "</antml:parameter>",
    "<|dsml|",
)
_HIGH_FREQ_TAG_LIMIT = 8
_THINK_CLOSE_TAG = "</think>"
_THINK_CLOSE_LIMIT = 4

_TAIL_WINDOW_CHARS = 4000
_SHINGLE_WINDOW_CHARS = 6000
_CHECK_STRIDE_CHARS = 64
_SHINGLE_MIN_TOTAL_CHARS = 24_000
_SHINGLE_SIZE = 24
_SHINGLE_STEP = 6
_SHINGLE_UNIQUE_RATIO_THRESHOLD = 0.28
_THINKING_HARD_CAP_CHARS = 96_000

_SENTENCE_SPLIT_RE = re.compile(r"[\r\n]+|[。！？!?]+")
_CODE_OR_QUOTE_LINE_RE = re.compile(
    r"^\s*(?:```|>|#|\||[-*+]\s|//|/\*|\*|\{|\}|\[|\]|\"|'|def\s|class\s|import\s|from\s|return\s|if\s|elif\s|else:|for\s|while\s|try:|except\s|const\s|let\s|var\s|function\s|https?://)",
    re.I,
)
_HAS_WORD_CHAR_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff]")

_FATAL_STATUS_CODES = frozenset({400, 401, 402, 403, 404, 413, 422})
_RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 525, 526, 529})

_FATAL_ERROR_MARKERS = (
    "已手动停止",
    "manual stop",
    "aborted by user",
    "invalid_api_key",
    "incorrect api key",
    "authentication",
    "unauthorized",
    "forbidden",
    "permission denied",
    "insufficient_quota",
    "insufficient balance",
    "insufficient_balance",
    "quota exceeded",
    "out of credit",
    "余额不足",
    "欠费",
    "context_length",
    "context length",
    "maximum context",
    "too many tokens",
    "prompt is too long",
    "token limit",
    "content_policy",
    "content policy",
    "safety filter",
    "invalid_request",
    "model_not_found",
    "does not exist",
)

_RETRYABLE_ERROR_MARKERS = (
    "timeout",
    "timed out",
    "read timeout",
    "connect timeout",
    "connection reset",
    "connection aborted",
    "connection broken",
    "connection closed",
    "remote disconnected",
    "remotedisconnected",
    "chunkedencodingerror",
    "incompleteread",
    "broken pipe",
    "unexpected eof",
    "eof",
    "ssl",
    "socket",
    "stream",
    "overloaded",
    "server_error",
    "internal server error",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "rate limit",
    "too many requests",
    "中途中断",
    "断开",
    "超时",
)


@dataclass(frozen=True)
class LoopHit:
    reason: str
    detail: str
    channel: str


class StreamLoopMonitor:
    """分通道实时监控流式分片，命中退化循环时返回 LoopHit。"""

    def __init__(
        self,
        *,
        tail_window: int = _TAIL_WINDOW_CHARS,
        shingle_window: int = _SHINGLE_WINDOW_CHARS,
        check_stride: int = _CHECK_STRIDE_CHARS,
        shingle_min_total: int = _SHINGLE_MIN_TOTAL_CHARS,
        thinking_hard_cap: int = _THINKING_HARD_CAP_CHARS,
    ) -> None:
        self._tail_window = max(1200, int(tail_window))
        self._shingle_window = max(self._tail_window, int(shingle_window))
        self._check_stride = max(1, int(check_stride))
        self._shingle_min_total = max(self._shingle_window, int(shingle_min_total))
        self._thinking_hard_cap = max(self._shingle_min_total, int(thinking_hard_cap))

        self._buf: dict[str, str] = {"thinking": "", "text": ""}
        self._total: dict[str, int] = {"thinking": 0, "text": 0}
        self._since_check: dict[str, int] = {"thinking": 0, "text": 0}
        self.hit: LoopHit | None = None

    def feed(self, channel: str, chunk: str) -> LoopHit | None:
        if self.hit is not None:
            return self.hit
        if not chunk:
            return None
        ch = "thinking" if channel == "thinking" else "text"
        max_keep = self._shingle_window if ch == "thinking" else self._tail_window
        buf = self._buf[ch] + chunk
        if len(buf) > max_keep:
            buf = buf[-max_keep:]
        self._buf[ch] = buf
        self._total[ch] += len(chunk)
        self._since_check[ch] += len(chunk)

        if ch == "thinking" and self._total[ch] >= self._thinking_hard_cap:
            self.hit = LoopHit(
                reason="reasoning-cap",
                detail=f"单轮思考累计已达 {self._total[ch]} 字符上限，触发硬熔断",
                channel=ch,
            )
            return self.hit

        urgent_tag = any(m in chunk for m in _FAST_TAG_MARKERS)
        if not urgent_tag and self._since_check[ch] < self._check_stride:
            return None
        self._since_check[ch] = 0

        tail = buf[-self._tail_window :]
        hit = self._check_bad_tags(ch, tail)
        if hit is not None:
            self.hit = hit
            return hit

        hit = self._check_tail_repeat(ch, tail)
        if hit is not None:
            self.hit = hit
            return hit

        hit = self._check_sentence_loop(ch, tail)
        if hit is not None:
            self.hit = hit
            return hit

        if ch == "thinking" and self._total[ch] >= self._shingle_min_total and len(buf) >= self._shingle_window:
            hit = self._check_shingle_collapse(ch, buf[-self._shingle_window :])
            if hit is not None:
                self.hit = hit
                return hit

        return None

    @staticmethod
    def _check_bad_tags(ch: str, tail: str) -> LoopHit | None:
        if not any(m in tail for m in _FAST_TAG_MARKERS):
            return None
        m = _BAD_TAG_SPAM_RE.search(tail)
        if m:
            sample = re.sub(r"\s+", "", m.group(0))[:64]
            return LoopHit(
                reason="bad-tag-spam",
                detail=f"检测到连续闭合内部标签刷屏（{sample}）",
                channel=ch,
            )
        low = tail.lower()
        think_cnt = low.count(_THINK_CLOSE_TAG)
        if think_cnt >= _THINK_CLOSE_LIMIT:
            return LoopHit(
                reason="bad-token",
                detail=f"尾窗内 {_THINK_CLOSE_TAG} 异常泄露 {think_cnt} 次",
                channel=ch,
            )
        for tag in _HIGH_FREQ_TAGS:
            cnt = low.count(tag)
            if cnt >= _HIGH_FREQ_TAG_LIMIT:
                return LoopHit(
                    reason="bad-token",
                    detail=f"尾窗内内部标签 {tag} 高频异常出现 {cnt} 次",
                    channel=ch,
                )
        return None

    @staticmethod
    def _check_tail_repeat(ch: str, tail: str) -> LoopHit | None:
        s = tail[-1200:].rstrip()
        n = len(s)
        if n < 60:
            return None
        max_u = min(180, n // 4)
        for u in range(8, max_u + 1):
            unit = s[-u:]
            # 跳过纯分隔符/空白/表格边框，避免误杀 Markdown 表格与横线
            compact = re.sub(r"\s+", "", unit)
            if len(set(compact)) < 3 or not _HAS_WORD_CHAR_RE.search(compact):
                continue
            count = 1
            pos = n - 2 * u
            while pos >= 0 and s[pos : pos + u] == unit:
                count += 1
                pos -= u
            span = u * count
            if count >= 4 and span >= 60 and (count >= 5 or span >= n * 0.5):
                preview = re.sub(r"\s+", " ", unit).strip()[:48]
                return LoopHit(
                    reason="tail-repeat",
                    detail=f"检测到尾部精确复读（{u} 字片段连续重复 {count} 次：{preview}）",
                    channel=ch,
                )
        return None

    @staticmethod
    def _check_sentence_loop(ch: str, tail: str) -> LoopHit | None:
        if len(tail) < 1200:
            return None
        limit = 7 if ch == "thinking" else 8
        counts: Counter[str] = Counter()
        for raw_seg in _SENTENCE_SPLIT_RE.split(tail):
            if not raw_seg or _CODE_OR_QUOTE_LINE_RE.match(raw_seg):
                continue
            norm = re.sub(r"\s+", " ", raw_seg).strip()
            if len(norm) < 22:
                continue
            compact = norm.replace(" ", "")
            if len(set(compact)) < 7:
                continue
            counts[norm] += 1
            if counts[norm] >= limit:
                return LoopHit(
                    reason="sentence-loop",
                    detail=f"检测到同句原地循环 {counts[norm]} 次（{norm[:48]}）",
                    channel=ch,
                )
        return None

    @staticmethod
    def _check_shingle_collapse(ch: str, window: str) -> LoopHit | None:
        total = 0
        uniq: set[str] = set()
        end = len(window) - _SHINGLE_SIZE + 1
        for i in range(0, end, _SHINGLE_STEP):
            total += 1
            uniq.add(window[i : i + _SHINGLE_SIZE])
        if total <= 0:
            return None
        ratio = len(uniq) / total
        if ratio < _SHINGLE_UNIQUE_RATIO_THRESHOLD:
            return LoopHit(
                reason="shingle-collapse",
                detail=f"长思考低熵打转（近 {len(window)} 字唯一片段率 {ratio:.2%} < {_SHINGLE_UNIQUE_RATIO_THRESHOLD:.0%}）",
                channel=ch,
            )
        return None


def strip_degenerate_thinking_tags(text: str) -> str:
    """清除单轮思考链中偶发残留的连续 >=3 个内部闭合标签段，防止同轮次步传染。"""
    if not text:
        return ""
    if not any(m in text for m in _FAST_TAG_MARKERS):
        return text
    cleaned = _BAD_TAG_SPAM_RE.sub("", text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def is_retryable_stream_error(status_code: int | None, error_text: str) -> bool:
    """判断流式中断是否属于可自动复活的瞬时故障（严格排除人工停止与致命 4xx/余额/风控错误）。"""
    low = str(error_text or "").lower()
    if any(m in low for m in _FATAL_ERROR_MARKERS):
        return False
    if status_code is not None and status_code in _FATAL_STATUS_CODES:
        return False
    if status_code is not None and status_code in _RETRYABLE_STATUS_CODES:
        return True
    if any(m in low for m in _RETRYABLE_ERROR_MARKERS):
        return True
    return False
