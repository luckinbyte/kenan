"""The detective's道具 — Conan's case-investigation tools.

Hard guarantees:
  * ``get_source`` only searches within the configured ``SOURCE_ROOT`` and reads
    a file by basename — never an arbitrary path.
  * ``svn_log`` / ``svn_schema`` / ``svn_xlsx_diff`` may only operate on a
    working copy within the server-configured ``WC_*`` roots; anything else is
    rejected before any subprocess runs.
  * Every subprocess invocation is bounded by ``TOOL_TIMEOUT`` and its output is
    capped, so a runaway diff can't eat the context window.

The tools shell out to ``svn.exe`` and ``svn-xlsx-diff.exe`` (both located by
the deployment's .env). They are read-only with respect to the SVN working
copy: svn log/info and the diff exe only inspect revisions, they never commit.
"""
from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.config import Settings
from app.security import PathEscapeError, within_roots

# Directories never descended into while searching for source by basename.
JUNK_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    ".tox", ".eggs", "dist", "build", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", ".idea", ".vscode", ".cache", "bin", "obj",
}

# basename → resolved path cache. SOURCE_ROOT is deployment-fixed, so a name
# always resolves to the same file; caching turns the recursive walk into O(1).
_source_cache: dict[str, Path] = {}


@dataclass
class ToolResult:
    ok: bool
    content: str = ""
    error: str | None = None
    truncated: bool = False


# --------------------------------------------------------------------------- #
# subprocess helper
# --------------------------------------------------------------------------- #

async def _run(cmd: list[str], timeout: float) -> tuple[int, str, str]:
    """Run a command, returning (returncode, stdout, stderr) as text.

    Raises ``RuntimeError`` on timeout (the process is killed). Output is decoded
    leniently: svn / the diff exe may emit GBK on a zh-CN Windows box, so we fall
    back to replace rather than crash on a stray byte.
    """
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        b_out, b_err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.communicate()
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(f"命令超时（{timeout:.0f}s）：{_short(cmd)}")
    out = _decode(b_out)
    err = _decode(b_err)
    return proc.returncode or 0, out, err


def _decode(b: bytes) -> str:
    if not b:
        return ""
    for enc in ("utf-8", "gbk", "mbcs"):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            continue
    return b.decode("utf-8", errors="replace")


def _short(cmd: list[str]) -> str:
    s = " ".join(str(c) for c in cmd)
    return s if len(s) <= 160 else s[:157] + "…"


def _cap(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit], True


# --------------------------------------------------------------------------- #
# get_source — find a source file by basename within SOURCE_ROOT
# --------------------------------------------------------------------------- #

def _find_source(filename: str, root: Path) -> Path | None:
    """Locate ``filename`` (matched by basename, case-insensitive) under root.

    Walks the tree once per unseen name; the result is cached. JUNK_DIRS are
    pruned. Returns the first match (a codebase rarely has two source files with
    the same basename), or None.
    """
    if filename in _source_cache:
        return _source_cache[filename]
    target = filename.strip().replace("\\", "/").split("/")[-1].lower()
    if not target:
        return None
    found: Path | None = None
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in JUNK_DIRS]
        for fn in filenames:
            if fn.lower() == target:
                found = Path(dirpath) / fn
                break
        if found:
            break
    _source_cache[filename] = found  # may be None — remember the miss too
    return found


async def get_source(
    filename: str,
    *,
    settings: Settings,
    start: int | None = None,
    end: int | None = None,
) -> ToolResult:
    root = settings.source_root
    if root is None or not root.exists():
        return ToolResult(ok=False, error="SOURCE_ROOT 未配置或不存在，无法获取源码")
    try:
        p = _find_source(filename, root)
    except OSError as e:
        return ToolResult(ok=False, error=f"搜索源码失败：{e}")
    if p is None:
        return ToolResult(ok=False, error=f"未在源码根找到文件：{filename}")
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return ToolResult(ok=False, error=f"读取失败：{e}")
    lines = text.splitlines()
    if start is not None or end is not None:
        s = max(1, start or 1)
        e = end or len(lines)
        lines = lines[s - 1:e]
        body = "\n".join(lines)
        head = f"{_rel(p, root)}:{s}-{e}\n"
    else:
        body = "\n".join(lines)
        head = f"{_rel(p, root)}\n"
    capped, truncated = _cap(body, settings.max_source_chars)
    return ToolResult(ok=True, content=head + capped, truncated=truncated)


def _rel(p: Path, base: Path) -> str:
    try:
        return str(p.resolve().relative_to(base.resolve()))
    except ValueError:
        return str(p)


# --------------------------------------------------------------------------- #
# svn_log — candidate-commit search within a configured working copy
# --------------------------------------------------------------------------- #

def _validate_wc(wc_path: str, settings: Settings) -> Path:
    """Resolve and sandbox a working-copy path against the configured roots."""
    if not settings.wc_roots:
        raise RuntimeError("服务端未配置任何 SVN 工作副本（WC_*），无法查询历史")
    return within_roots(wc_path, settings.wc_roots)


async def svn_log(
    wc_path: str,
    start_time: str,
    end_time: str,
    *,
    settings: Settings,
    limit: int = 20,
    file: str | None = None,
) -> ToolResult:
    try:
        wc = _validate_wc(wc_path, settings)
    except (PathEscapeError, RuntimeError) as e:
        return ToolResult(ok=False, error=str(e))
    target = wc
    if file:
        candidate = (wc / file).resolve(strict=False)
        # The file must still live under one of the roots.
        try:
            within_roots(str(candidate), settings.wc_roots)
        except PathEscapeError as e:
            return ToolResult(ok=False, error=str(e))
        target = candidate
    if not re.match(r"^\d{4}-\d{2}-\d{2}", start_time) or not re.match(r"^\d{4}-\d{2}-\d{2}", end_time):
        return ToolResult(ok=False, error="时间格式应为 YYYY-MM-DDTHH:MM:SS，例如 2026-05-21T17:19:59")
    rev = f"{{{start_time}}}:{{{end_time}}}"
    cmd = [
        settings.svn_path, "log", "-r", rev, "-l", str(max(1, min(int(limit or 20), 200))),
        "--non-interactive", str(target),
    ]
    try:
        code, out, err = await _run(cmd, settings.tool_timeout)
    except RuntimeError as e:
        return ToolResult(ok=False, error=str(e))
    if code != 0:
        return ToolResult(ok=False, error=f"svn log 失败：{err.strip() or out.strip()}")
    capped, truncated = _cap(out, settings.max_tool_chars)
    return ToolResult(ok=True, content=capped or "(该时间段内无提交)", truncated=truncated)


# --------------------------------------------------------------------------- #
# diff exe wrappers — schema + version diff
# --------------------------------------------------------------------------- #

def _diff_base_cmd(settings: Settings, *, schema: bool, wc_path: str, file: str | None) -> list[str] | ToolResult:
    if settings.diff_exe is None or not Path(settings.diff_exe).exists():
        return ToolResult(ok=False, error="DIFF_EXE 未配置或不存在（svn-xlsx-diff.exe）")
    try:
        wc = _validate_wc(wc_path, settings)
    except (PathEscapeError, RuntimeError) as e:
        return ToolResult(ok=False, error=str(e))
    if not file:
        return ToolResult(ok=False, error="需要 --file 指定要对比的文件（相对工作副本的路径）")
    cmd: list[str] = [str(settings.diff_exe)]
    if schema:
        cmd += ["--schema"]
    cmd += ["--wc-path", str(wc), "--file", file, "--svn-path", settings.svn_path]
    return cmd


async def svn_schema(
    wc_path: str, rev: str, file: str, *, settings: Settings,
) -> ToolResult:
    built = _diff_base_cmd(settings, schema=True, wc_path=wc_path, file=file)
    if isinstance(built, ToolResult):
        return built
    cmd = built + [str(rev), "-v"]
    return await _run_diff(cmd, settings, label="schema")


async def svn_xlsx_diff(
    wc_path: str,
    rev1: str,
    rev2: str,
    file: str,
    *,
    settings: Settings,
    search: str | None = None,
) -> ToolResult:
    built = _diff_base_cmd(settings, schema=False, wc_path=wc_path, file=file)
    if isinstance(built, ToolResult):
        return built
    cmd = built + ["-r", f"{rev1}:{rev2}", "-v"]
    if search:
        cmd += ["-s", str(search)]
    return await _run_diff(cmd, settings, label="diff")


async def _run_diff(cmd: list[str], settings: Settings, *, label: str) -> ToolResult:
    try:
        code, out, err = await _run(cmd, settings.tool_timeout)
    except RuntimeError as e:
        return ToolResult(ok=False, error=str(e))
    if code != 0:
        return ToolResult(ok=False, error=f"{label} 执行失败：{err.strip() or out.strip()}")
    json_text = _extract_json(out)
    if not json_text:
        # No JSON on stdout — usually means no changes / file unchanged.
        tail = (out or err).strip()
        return ToolResult(ok=True, content=tail or "(无差异输出)")
    capped, truncated = _cap(json_text, settings.max_tool_chars)
    return ToolResult(ok=True, content=capped, truncated=truncated)


def _extract_json(stdout: str) -> str:
    """Pull the JSON document out of the diff exe's stdout.

    The exe prints verbose progress to stdout too (with -v); the JSON is the
    largest balanced ``{...}`` / ``[...]`` block. Find the first ``{`` or ``[``
    and take from there to its matching close (best-effort brace counting).
    """
    s = stdout
    start = -1
    open_ch = ""
    for i, ch in enumerate(s):
        if ch in "{[":
            start = i
            open_ch = ch
            break
    if start < 0:
        return ""
    close = "}" if open_ch == "{" else "]"
    depth = 0
    instr = False
    esc = False
    for i in range(start, len(s)):
        ch = s[i]
        if instr:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                instr = False
            continue
        if ch == '"':
            instr = True
        elif ch == open_ch:
            depth += 1
        elif ch == close:
            depth -= 1
            if depth == 0:
                return s[start:i + 1]
    return s[start:]  # truncated JSON; better than nothing


# --------------------------------------------------------------------------- #
# dispatch + schemas
# --------------------------------------------------------------------------- #

async def call_tool(name: str, args: dict[str, Any], *, settings: Settings) -> ToolResult:
    """Async dispatch — the one the agent loop uses.

    Awaiting the coroutine (rather than a sync call) is what lets the Stop button
    cancel a running ``svn`` / diff subprocess mid-flight.
    """
    try:
        if name == "get_source":
            return await get_source(
                args["filename"], settings=settings,
                start=args.get("start"), end=args.get("end"),
            )
        if name == "svn_log":
            return await svn_log(
                args["wc_path"], args["start_time"], args["end_time"], settings=settings,
                limit=int(args.get("limit", 20)), file=args.get("file"),
            )
        if name == "svn_schema":
            return await svn_schema(
                args["wc_path"], args["rev"], args["file"], settings=settings,
            )
        if name == "svn_xlsx_diff":
            return await svn_xlsx_diff(
                args["wc_path"], args["rev1"], args["rev2"], args["file"], settings=settings,
                search=args.get("search"),
            )
        return ToolResult(ok=False, error=f"unknown tool: {name}")
    except KeyError as e:
        return ToolResult(ok=False, error=f"missing argument: {e}")
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 - never let a tool crash the turn
        return ToolResult(ok=False, error=f"{type(e).__name__}: {e}")


def tool_schemas() -> list[dict]:
    """OpenAI-style function schemas for the detective tools."""
    return [
        {
            "type": "function",
            "function": {
                "name": "get_source",
                "description": (
                    "手表型麻醉枪 —— 按文件名（basename）在源码根中定位并读取 C++ 源码，"
                    "结合报错行号分析出错逻辑。返回源码正文（前端只看到文件名:行号）。"
                    "可选 start/end 读取指定行范围。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "filename": {"type": "string", "description": "源码文件名，如 GameDataLoader.cpp"},
                        "start": {"type": "integer", "description": "起始行（1 基，含），可选"},
                        "end": {"type": "integer", "description": "结束行（1 基，含），可选"},
                    },
                    "required": ["filename"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "svn_log",
                "description": (
                    "查阅卷宗 —— 在指定 SVN 工作副本的时间段内查找提交记录，定位嫌疑提交。"
                    "wc_path 必须使用系统提示词中给出的配置路径之一。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "wc_path": {"type": "string", "description": "SVN 工作副本路径（配置的案发现场之一）"},
                        "start_time": {"type": "string", "description": "起始时间，YYYY-MM-DDTHH:MM:SS"},
                        "end_time": {"type": "string", "description": "结束时间，YYYY-MM-DDTHH:MM:SS"},
                        "limit": {"type": "integer", "description": "最多返回条数，默认 20"},
                        "file": {"type": "string", "description": "可选：只查指定文件（相对工作副本的路径）的修改历史"},
                    },
                    "required": ["wc_path", "start_time", "end_time"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "svn_schema",
                "description": (
                    "取证表头 —— 获取指定版本 xlsx/csv 文件前两行（字段名+描述），"
                    "建立列字母（A/B/C…）与字段名的映射，供后续 diff 分析时用人话描述字段。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "wc_path": {"type": "string"},
                        "rev": {"type": "string", "description": "SVN 版本号"},
                        "file": {"type": "string", "description": "目标文件（相对工作副本路径）"},
                    },
                    "required": ["wc_path", "rev", "file"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "svn_xlsx_diff",
                "description": (
                    "蝴蝶结变声器 —— 对比两个 SVN 版本间指定 xlsx/csv 文件的单元格差异，输出 JSON："
                    "files[].sheets[].changes[]（cell / change_type=added|removed|modified / old_value / new_value）。"
                    "带 search 时只返回包含该值的行变化并附带 row_contexts。"
                    "优先用 search 锁定报错里出现的具体值（如 ID）。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "wc_path": {"type": "string"},
                        "rev1": {"type": "string", "description": "起始版本（较小）"},
                        "rev2": {"type": "string", "description": "结束版本（较大）"},
                        "file": {"type": "string", "description": "目标文件（相对工作副本路径）"},
                        "search": {"type": "string", "description": "可选：只输出包含该值的行变化（大小写不敏感子串匹配）"},
                    },
                    "required": ["wc_path", "rev1", "rev2", "file"],
                },
            },
        },
    ]


ASK_USER_SCHEMA = {
    "type": "function",
    "function": {
        "name": "ask_user",
        "description": (
            "向报案人追问。当日志信息不全（如缺少报错源码文件名、时间戳）时调用，"
            "请用户补充粘贴，而不是自行猜测。不要用它询问 SVN 路径——案发现场已由服务端配置。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "一个聚焦的问题，请用户补充什么信息。"},
            },
            "required": ["question"],
        },
    },
}
