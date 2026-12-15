"""开发期工具（开源版）：受控代码写入、台账追加、会话按 ID 直读、白名单命令。

设计原则：
- 代码写入只覆盖「能立刻回滚」的工程路径，`ai_agent.py` 自身与凭据/数据目录永久禁写；
- 台账只做 **append**，永不整文件覆盖（红线：台账只增不改）；
- 命令执行不开 shell，白名单程序 + 禁止 `git push` 类远端操作。
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.locks import atomic_write_text_safe, interprocess_file_lock

ROOT_DIR = Path(__file__).resolve().parent.parent
RESULTS_DIR = ROOT_DIR / "results"
AGENT_SESSIONS_DIR = RESULTS_DIR / "agent_sessions"

_WRITE_DIRS: Dict[str, tuple[str, ...]] = {
    "core": (".py",),
    "docs": (".md", ".json"),
    "scripts": (".py",),
    "tests": (".py",),
    "scratch": (".py", ".md", ".json", ".txt", ".jsonl"),
    ".github": (".yml", ".yaml"),
    "bin": (".ps1", ".bat", ".cmd"),
    ".agents/skills": (".md", ".py", ".json", ".yaml", ".yml", ".txt"),
}
_ROOT_FILES = frozenset({"requirements.txt", "pytest.ini", "pyproject.toml", "setup.cfg", "readme.md", "readme_en.md"})
_FORBIDDEN_DIRS = frozenset({"data", "config", "results"})
_FORBIDDEN_SELF = "core/ai_agent.py"


def resolve_writable(raw_path: str) -> Path:
    """校验并解析可写路径；越界/敏感路径直接 ValueError。"""
    cleaned = str(raw_path or "").strip().replace("\\", "/").lstrip("/")
    if not cleaned or "\x00" in cleaned or ":" in cleaned or ".." in cleaned.split("/"):
        raise ValueError(f"非法的目标路径: {raw_path!r}")
    root = ROOT_DIR.resolve()
    target = (root / cleaned).resolve()
    if root not in target.parents:
        raise ValueError(f"路径越界，禁止写出工程根目录: {raw_path!r}")
    rel = str(target.relative_to(root)).replace("\\", "/")
    low = rel.lower()
    parts = [p.lower() for p in rel.split("/")]
    if any(p in _FORBIDDEN_DIRS for p in parts):
        raise ValueError(f"安全拦截：data/config/results 禁止整文件写入（台账请用 append_ledger）: {rel}")
    if low == _FORBIDDEN_SELF:
        raise ValueError("安全拦截：禁止任何自动化工具改写 core/ai_agent.py 自身")
    if "__pycache__" in parts:
        raise ValueError(f"禁止修改缓存目录: {rel}")
    if len(parts) == 1:
        if low in _ROOT_FILES:
            return target
        raise ValueError(f"根目录仅允许写 {sorted(_ROOT_FILES)}（收到: {rel}）")
    joined = "/".join(parts[:2]) if parts[0] == ".agents" else parts[0]
    if joined in _WRITE_DIRS:
        exts = _WRITE_DIRS[joined]
        if target.suffix.lower() not in exts:
            raise ValueError(f"目录 {joined}/ 仅允许 {'/'.join(exts)}（收到: {target.suffix or '无后缀'}）")
        return target
    raise ValueError(
        f"仅允许写 core/*.py、docs/*.md|json、scripts/*.py、tests/*.py、scratch/**、"
        f".github/workflows/*.yml、bin/*.ps1、根级 {sorted(_ROOT_FILES)}（收到: {rel}）"
    )


def write_core_file(raw_path: str, content: str) -> Dict[str, Any]:
    target = resolve_writable(raw_path)
    text = str(content or "")
    if not text.strip():
        return {"ok": False, "error": "content 不能为空"}
    if target.suffix == ".py":
        try:
            compile(text, str(target), "exec")
        except SyntaxError as exc:
            return {"ok": False, "error": f"Python 语法错误：{exc}"}
    if target.exists():
        backup = target.with_suffix(target.suffix + ".bak")
        try:
            backup.write_bytes(target.read_bytes())
        except OSError:
            pass
    atomic_write_text_safe(target, text)
    return {"ok": True, "path": str(target.relative_to(ROOT_DIR.resolve())).replace("\\", "/"),
            "bytes": len(text.encode("utf-8")), "backup": True}


def patch_core_file(raw_path: str, old_text: str, new_text: str, *, replace_all: bool = False) -> Dict[str, Any]:
    target = resolve_writable(raw_path)
    if not target.is_file():
        return {"ok": False, "error": f"目标文件不存在: {raw_path}（新建请用 write_core_file）"}
    old = str(old_text or "")
    if not old:
        return {"ok": False, "error": "old_text 不能为空"}
    before = target.read_text(encoding="utf-8", errors="ignore")
    hits = before.count(old)
    if hits == 0:
        return {"ok": False, "error": "未找到匹配的 old_text"}
    if hits > 1 and not replace_all:
        return {"ok": False, "error": f"old_text 命中 {hits} 处，请补充上下文或设 replace_all=true"}
    after = before.replace(old, str(new_text or ""), -1 if replace_all else 1)
    if target.suffix == ".py":
        try:
            compile(after, str(target), "exec")
        except SyntaxError as exc:
            return {"ok": False, "error": f"补丁会导致语法错误，已拒绝：{exc}"}
    atomic_write_text_safe(target, after)
    return {"ok": True, "path": str(target.relative_to(ROOT_DIR.resolve())).replace("\\", "/"), "replaced": hits if replace_all else 1}


def append_ledger(raw_path: str, lines: List[str]) -> Dict[str, Any]:
    """只允许 results/**/*.txt|.jsonl 追加，自动跳过重复行。"""
    cleaned = str(raw_path or "").strip().replace("\\", "/").lstrip("/")
    if not cleaned or ".." in cleaned.split("/") or ":" in cleaned:
        raise ValueError(f"非法的台账路径: {raw_path!r}")
    root = ROOT_DIR.resolve()
    target = (root / cleaned).resolve()
    if root not in target.parents:
        raise ValueError("路径越界")
    rel = str(target.relative_to(root)).replace("\\", "/")
    if not rel.startswith("results/"):
        raise ValueError(f"台账追加仅允许 results/ 目录（收到: {rel}）")
    if target.suffix.lower() not in (".txt", ".jsonl"):
        raise ValueError(f"台账仅允许 .txt/.jsonl（收到: {target.suffix or '无后缀'}）")
    clean = [str(l).strip() for l in (lines or []) if str(l).strip()]
    if not clean:
        return {"ok": True, "path": rel, "appended": 0, "skipped_duplicates": 0}
    target.parent.mkdir(parents=True, exist_ok=True)
    with interprocess_file_lock(target):
        existing = set()
        if target.is_file():
            existing = {l.strip() for l in target.read_text(encoding="utf-8", errors="ignore").splitlines() if l.strip()}
        todo = [l for l in dict.fromkeys(clean) if l not in existing]
        if todo:
            need_nl = False
            if target.is_file() and target.stat().st_size > 0:
                try:
                    with open(target, "rb") as f:
                        f.seek(-1, 2)
                        need_nl = f.read(1) != b"\n"
                except OSError:
                    need_nl = False
            with open(target, "a", encoding="utf-8") as f:
                if need_nl:
                    f.write("\n")
                for l in todo:
                    f.write(l + "\n")
                f.flush()
    return {"ok": True, "path": rel, "appended": len(todo), "skipped_duplicates": len(clean) - len(todo)}


def read_transcript(session_id: str, *, offset: int = 0, limit: int = 40, keyword: str = "") -> Dict[str, Any]:
    """按 session_id 直读本地会话 JSON（分页 + 关键字），无需翻目录。"""
    sid = str(session_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_\-]{4,64}", sid):
        raise ValueError(f"非法 session_id: {session_id!r}")
    path = AGENT_SESSIONS_DIR / f"{sid}.json"
    if not path.is_file():
        raise ValueError(f"会话不存在: {sid}")
    data = json.loads(path.read_text(encoding="utf-8"))
    msgs = [m for m in (data.get("messages") or []) if isinstance(m, dict)]
    kw = str(keyword or "").strip().lower()
    if kw:
        msgs = [m for m in msgs if kw in str(m.get("content") or "").lower() or kw in str(m.get("role") or "").lower()]
    total = len(msgs)
    start = max(0, min(int(offset or 0), total))
    page = max(1, min(200, int(limit or 40)))
    chunk = msgs[start:start + page]
    out = []
    for m in chunk:
        content = str(m.get("content") or "")
        out.append({"role": str(m.get("role") or ""), "ts": str(m.get("ts") or ""),
                    "content": content[:2000], "content_len": len(content)})
    return {"id": sid, "title": str(data.get("title") or ""), "status": str(data.get("status") or ""),
            "total": total, "offset": start, "returned": len(out),
            "next_offset": (start + len(out)) if (start + len(out)) < total else None, "messages": out}


_ALLOW = frozenset({"python", "python3", "py", "pytest", "git", "node", "pnpm", "npm", "npx"})
_GIT_BLOCKED = frozenset({"push", "remote", "clean", "reset", "filter-branch"})
_META = re.compile(r"[|&;<>`$\n\r]|\$\(")


def parse_dev_command(command: str) -> List[str]:
    text = str(command or "").strip()
    if not text:
        raise ValueError("command 不能为空")
    if _META.search(text):
        raise ValueError("命令包含管道/重定向/子shell，请拆成单条命令")
    argv = shlex.split(text, posix=True)
    if not argv:
        raise ValueError("command 不能为空")
    prog = Path(argv[0]).name.lower()
    if prog.endswith(".exe"):
        prog = prog[:-4]
    if prog not in _ALLOW:
        raise ValueError(f"仅允许 {'/'.join(sorted(_ALLOW))}（收到: {prog}）")
    if prog == "git":
        sub = next((a for a in argv[1:] if not a.startswith("-")), "")
        if sub.lower() in _GIT_BLOCKED:
            raise ValueError(f"禁止 git {sub}：远端推送/清空/强制重置必须由人执行")
    return argv


def run_dev_command(command: str, *, cwd: str = "", timeout_sec: int = 120) -> Dict[str, Any]:
    argv = parse_dev_command(command)
    root = ROOT_DIR.resolve()
    work = (root / cwd).resolve() if str(cwd or "").strip() else root
    if work != root and root not in work.parents:
        raise ValueError("cwd 越界（必须在本工程目录内）")
    timeout = max(5, min(600, int(timeout_sec or 120)))
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run(argv, cwd=str(work), capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, env=env,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"命令超时（{timeout}s）", "command": argv}
    return {"ok": proc.returncode == 0, "exit_code": proc.returncode, "command": argv,
            "stdout_tail": (proc.stdout or "")[-8000:], "stderr_tail": (proc.stderr or "")[-8000:]}


# --------------------------------------------------------------------------- #
# Agent 工具注册（schema + dispatch）
# --------------------------------------------------------------------------- #
def _fn(name: str, desc: str, props: Dict[str, Any], required: List[str]) -> Dict[str, Any]:
    return {"type": "function", "function": {"name": name, "description": desc,
                                             "parameters": {"type": "object", "properties": props, "required": required}}}


SCHEMAS: List[Dict[str, Any]] = [
    _fn("write_core_file", "受控写入工程源码/文档（core/*.py、tests/*.py、scripts/*.py、docs/*.md|json、"
        "scratch/**、.github/workflows/*.yml、bin/*.ps1 与根级工程文件）；data/config/results 与 core/ai_agent.py 永久禁写。"
        "写 .py 会先做语法编译校验，覆写前自动留 .bak。",
        {"path": {"type": "string", "description": "相对工程根目录的路径"},
         "content": {"type": "string", "description": "完整文件内容"}}, ["path", "content"]),
    _fn("patch_core_file", "对受控路径做定点文本替换（same whitelist as write_core_file），"
        "命中多处需 replace_all=true；改完会重新编译校验，语法错误直接拒绝。",
        {"path": {"type": "string", "description": "相对工程根目录的路径"},
         "old_text": {"type": "string", "description": "要替换的原文"},
         "new_text": {"type": "string", "description": "替换后的文本"},
         "replace_all": {"type": "boolean", "description": "是否替换所有命中（默认 false）"}},
        ["path", "old_text", "new_text"]),
    _fn("append_ledger", "只允许向 results/**/*.txt|*.jsonl 追加行（如 results/accounts.txt 成号台账）："
        "跨进程加锁、自动跳过重复行、绝不覆盖已有内容。",
        {"path": {"type": "string", "description": "台账相对路径"},
         "lines": {"type": "array", "items": {"type": "string"}, "description": "要追加的行"}},
        ["path", "lines"]),
    _fn("read_session_transcript", "按 session_id 直读本地会话完整对话（分页 + 关键字过滤），不需要翻 results/agent_sessions 目录。"
        "返回 total/offset/next_offset，按 next_offset 继续翻页。",
        {"session_id": {"type": "string", "description": "目标会话 ID"},
         "offset": {"type": "integer", "description": "起始下标（默认 0）"},
         "limit": {"type": "integer", "description": "每页条数（1~200，默认 40）"},
         "keyword": {"type": "string", "description": "可选关键字过滤"}},
        ["session_id"]),
    _fn("run_dev_command", "执行白名单开发命令：python/pytest/git/node/pnpm/npm/npx。"
        "不支持管道与重定向；git push/remote/clean/reset 明确禁止（必须由人执行）。",
        {"command": {"type": "string", "description": "完整命令"},
         "cwd": {"type": "string", "description": "相对工程根目录的工作目录（默认根目录）"},
         "timeout_sec": {"type": "integer", "description": "超时秒数（5~600，默认 120）"}},
        ["command"]),
]

DEV_TOOL_NAMES = frozenset({"write_core_file", "patch_core_file", "append_ledger",
                            "read_session_transcript", "run_dev_command"})


def dispatch(name: str, args: Dict[str, Any]) -> tuple[bool, str]:
    """执行开发期工具，返回 (ok, json_text) 与 ai_agent 现有约定一致。"""
    a = args if isinstance(args, dict) else {}
    try:
        if name == "write_core_file":
            res = write_core_file(str(a.get("path") or ""), str(a.get("content") or ""))
        elif name == "patch_core_file":
            res = patch_core_file(str(a.get("path") or ""), str(a.get("old_text") or ""),
                                  str(a.get("new_text") or ""), replace_all=bool(a.get("replace_all")))
        elif name == "append_ledger":
            res = append_ledger(str(a.get("path") or ""), [str(x) for x in (a.get("lines") or [])])
        elif name == "read_session_transcript":
            res = read_transcript(str(a.get("session_id") or ""),
                                  offset=int(a.get("offset") or 0), limit=int(a.get("limit") or 40),
                                  keyword=str(a.get("keyword") or ""))
        elif name == "run_dev_command":
            res = run_dev_command(str(a.get("command") or ""), cwd=str(a.get("cwd") or ""),
                                  timeout_sec=int(a.get("timeout_sec") or 120))
        else:
            return False, f"未知开发工具: {name}"
    except ValueError as exc:
        return False, str(exc)
    except Exception as exc:
        return False, f"{name} 执行异常: {exc}"
    return bool(res.get("ok")), json.dumps(res, ensure_ascii=False)
