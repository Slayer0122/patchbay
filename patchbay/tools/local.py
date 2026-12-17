"""M1/M2 本地核心工具：read / glob / grep / write / edit / shell。

纯本机执行，不依赖网络；路径一律经 Workspace 边界检查。
所有工具都返回 JSON 字符串（工具结果交回模型），异常转成 `{"ok": false, "error": ...}`
而不是抛出——单个工具失败不应中断整轮对话。
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import sys
import time

from .guard import MAX_RESULT_CHARS, Workspace, truncate
from .web import WEB_TOOL_DEFS, call_web_tool

MAX_READ_LINES = 500
MAX_GLOB_RESULTS = 200
MAX_GREP_MATCHES = 100
MAX_SCAN_FILE_BYTES = 2 * 1024 * 1024
_SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv",
              ".mypy_cache", ".pytest_cache", ".ruff_cache"}

# 只读工具自动放行；写/改/执行工具按审批策略处理（tools.approval）。
# web_fetch / web_search 也属只读（纯外部查询，不写本机文件）；内容按不可信数据处理。
READONLY_TOOLS = ("read", "glob", "grep", "web_fetch", "web_search")
NEEDS_APPROVAL_TOOLS = ("write", "edit", "shell")

TOOL_DEFS = [
    {
        "type": "function",
        "function": {
            "name": "read",
            "description": ("读取工作区内文本文件，返回带行号的分页内容。"
                            "大文件用 offset/limit 翻页。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "工作区内相对路径或绝对路径"},
                    "offset": {"type": "integer", "description": "起始行号（从 1 开始，默认 1）"},
                    "limit": {"type": "integer", "description": "最多读取行数（默认 200，最大 500）"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "glob",
            "description": "按通配符查找工作区内的文件路径（支持 ** 递归，如 **/*.md）",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "通配模式，如 *.py 或 **/*.md"},
                    "path": {"type": "string", "description": "起始子目录（默认工作区根）"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": "按正则表达式搜索工作区内文本文件内容，返回 路径:行号:内容",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "正则表达式"},
                    "path": {"type": "string", "description": "起始子目录（默认工作区根）"},
                    "include": {"type": "string", "description": "文件名通配过滤（默认 *）"},
                    "max_results": {"type": "integer", "description": "最多返回条数（默认 100）"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write",
            "description": "在工作区内创建或覆盖文件（需用户审批）。写入完整内容。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "工作区内路径"},
                    "content": {"type": "string", "description": "完整文件内容"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit",
            "description": "在工作区内对文本文件做唯一匹配替换（需用户审批）",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "工作区内路径"},
                    "old": {"type": "string", "description": "要替换的原文（默认必须唯一匹配）"},
                    "new": {"type": "string", "description": "替换后的文本"},
                    "replace_all": {"type": "boolean", "description": "是否替换全部匹配（默认 false）"},
                },
                "required": ["path", "old", "new"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "shell",
            "description": ("在工作区内执行本机命令并返回退出码/stdout/stderr（需用户审批）。"
                            "用于运行脚本、构建、测试等。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "要执行的命令"},
                },
                "required": ["command"],
            },
        },
    },
]


TOOL_DEFS = TOOL_DEFS + list(WEB_TOOL_DEFS)


def _ok(data) -> str:
    return json.dumps({"ok": True, **data}, ensure_ascii=False)


def _err(msg: str) -> str:
    return json.dumps({"ok": False, "error": str(msg)}, ensure_ascii=False)


def _is_probably_binary(raw: bytes) -> bool:
    return b"\x00" in raw[:8192]


def _read_lines(ws: Workspace, args: dict) -> str:
    path = ws.resolve(args.get("path"), must_exist=True)
    if os.path.isdir(path):
        return _err("目标是目录；请用 glob 列文件")
    try:
        offset = max(1, int(args.get("offset") or 1))
    except (TypeError, ValueError):
        offset = 1
    try:
        limit = int(args.get("limit") or 200)
    except (TypeError, ValueError):
        limit = 200
    limit = max(1, min(limit, MAX_READ_LINES))
    with open(path, "rb") as f:
        raw = f.read(MAX_SCAN_FILE_BYTES + 1)
    if len(raw) > MAX_SCAN_FILE_BYTES:
        return _err(f"文件过大（超过 {MAX_SCAN_FILE_BYTES // 1024} KB），请用 grep 定位片段")
    if _is_probably_binary(raw):
        return _err("看起来是二进制文件，无法按文本读取")
    text = raw.decode("utf-8", "replace")
    lines = text.splitlines()
    total = len(lines)
    start = min(offset - 1, total)
    chunk = lines[start:start + limit]
    shown = "\n".join(f"{start + i + 1}\t{ln}" for i, ln in enumerate(chunk))
    end = start + len(chunk)
    footer = f"\n（共 {total} 行，显示第 {start + 1}-{end} 行" + (
        "；还有更多，请用 offset 继续" if end < total else "") + "）"
    if start >= total:
        return _ok({"path": ws.rel(path), "content": f"（空文件或起始行超出范围，共 {total} 行）"})
    return _ok({"path": ws.rel(path), "content": truncate(shown + footer, MAX_RESULT_CHARS)})


def _iter_files(root: str):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for name in sorted(filenames):
            yield os.path.join(dirpath, name)


def _match_rel(rel: str, pattern: str) -> bool:
    rel = rel.replace("\\", "/")
    pattern = pattern.replace("\\", "/")
    if "/" not in pattern:
        return fnmatch.fnmatch(os.path.basename(rel), pattern)
    return fnmatch.fnmatch(rel, pattern)


def _glob(ws: Workspace, args: dict) -> str:
    pattern = str(args.get("pattern") or "").strip()
    if not pattern:
        return _err("pattern 不能为空")
    base = ws.resolve(args.get("path") or ".", must_exist=True)
    if not os.path.isdir(base):
        return _err("path 不是目录")
    hits = []
    total = 0
    for fp in _iter_files(base):
        rel = os.path.relpath(fp, base).replace("\\", "/")
        if _match_rel(rel, pattern):
            total += 1
            if len(hits) < MAX_GLOB_RESULTS:
                hits.append(ws.rel(fp))
    suffix = "" if total <= len(hits) else f"\n…（共 {total} 个匹配，只显示前 {len(hits)} 个）"
    return _ok({"matches": hits, "truncated": total > len(hits),
                "content": truncate("\n".join(hits) + suffix, MAX_RESULT_CHARS)})


def _grep(ws: Workspace, args: dict) -> str:
    pattern = str(args.get("pattern") or "")
    if not pattern:
        return _err("pattern 不能为空")
    try:
        rx = re.compile(pattern)
    except re.error as exc:
        return _err(f"正则表达式无效：{exc}")
    base = ws.resolve(args.get("path") or ".", must_exist=True)
    include = str(args.get("include") or "*")
    try:
        limit = int(args.get("max_results") or MAX_GREP_MATCHES)
    except (TypeError, ValueError):
        limit = MAX_GREP_MATCHES
    limit = max(1, min(limit, MAX_GREP_MATCHES))
    out = []
    hit_files = 0
    for fp in (_iter_files(base) if os.path.isdir(base) else [base]):
        rel = os.path.relpath(fp, base).replace("\\", "/")
        if os.path.isdir(base) and not fnmatch.fnmatch(os.path.basename(fp), include):
            continue
        try:
            if os.path.getsize(fp) > MAX_SCAN_FILE_BYTES:
                continue
            with open(fp, "rb") as f:
                raw = f.read()
        except OSError:
            continue
        if _is_probably_binary(raw):
            continue
        txt = raw.decode("utf-8", "replace")
        matched_here = False
        for i, ln in enumerate(txt.splitlines(), 1):
            if rx.search(ln):
                if not matched_here:
                    hit_files += 1
                    matched_here = True
                if len(out) < limit:
                    out.append(f"{ws.rel(fp)}:{i}: {ln[:500]}")
    body = "\n".join(out)
    return _ok({"matches": out, "files": hit_files, "truncated": len(out) >= limit,
                "content": truncate(body, MAX_RESULT_CHARS)})


def _write(ws: Workspace, args: dict) -> str:
    raw_path = args.get("path")
    content = args.get("content")
    if not isinstance(content, str):
        return _err("content 必须是字符串")
    target = ws.resolve(raw_path, must_exist=False)
    parent = os.path.dirname(target)
    os.makedirs(parent, exist_ok=True)
    # 建目录后再核一次，防止父目录里存在指向工作区外的符号链接
    target = ws.resolve(raw_path, must_exist=False)
    existed = os.path.exists(target)
    before = 0
    if existed:
        if os.path.isdir(target):
            return _err("目标路径是目录")
        try:
            before = os.path.getsize(target)
        except OSError:
            before = 0
    with open(target, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    return _ok({"path": ws.rel(target), "bytes": len(content.encode("utf-8")),
                "overwritten": existed, "previous_bytes": before})


def _edit(ws: Workspace, args: dict) -> str:
    old = args.get("old")
    new = args.get("new")
    if not isinstance(old, str) or not isinstance(new, str):
        return _err("old/new 必须是字符串")
    if not old:
        return _err("old 不能为空")
    target = ws.resolve(args.get("path"), must_exist=True)
    if os.path.isdir(target):
        return _err("目标路径是目录")
    with open(target, "rb") as f:
        raw = f.read(MAX_SCAN_FILE_BYTES + 1)
    if len(raw) > MAX_SCAN_FILE_BYTES:
        return _err("文件过大，无法编辑")
    if _is_probably_binary(raw):
        return _err("二进制文件无法编辑")
    text = raw.decode("utf-8", "replace")
    count = text.count(old)
    if count == 0:
        return _err("未找到要替换的原文（注意空格、换行与缩进必须一致）")
    replace_all = bool(args.get("replace_all"))
    if count > 1 and not replace_all:
        return _err(f"原文出现 {count} 次，不唯一；请提供更多上下文，或设 replace_all=true")
    if replace_all:
        updated = text.replace(old, new)
    else:
        updated = text.replace(old, new, 1)
    with open(target, "w", encoding="utf-8", newline="\n") as f:
        f.write(updated)
    return _ok({"path": ws.rel(target), "replacements": count if replace_all else 1})


def _decode_out(raw: bytes) -> str:
    if raw is None:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return raw.decode("gbk", "replace")
        except Exception:
            return raw.decode("utf-8", "replace")


def _shell(ws: Workspace, args: dict, timeout: int = 120) -> str:
    cmd = str(args.get("command") or "").strip()
    if not cmd:
        return _err("command 不能为空")
    timeout = max(1, int(timeout or 120))
    kwargs = dict(cwd=ws.root, shell=True, stdout=subprocess.PIPE,
                  stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
    if os.name == "nt":
        try:
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        except Exception:
            pass
    t0 = time.time()
    try:
        proc = subprocess.run(cmd, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired as exc:
        return _err(f"命令超时（超过 {timeout} 秒）已终止；"
                    f"stdout={truncate(_decode_out(exc.stdout or b''), 4000)} "
                    f"stderr={truncate(_decode_out(exc.stderr or b''), 2000)}")
    except Exception as exc:
        return _err(f"命令无法执行：{exc}")
    out = truncate(_decode_out(proc.stdout), MAX_RESULT_CHARS)
    err = truncate(_decode_out(proc.stderr), MAX_RESULT_CHARS // 2)
    return _ok({"exit_code": proc.returncode, "stdout": out, "stderr": err,
                "duration_ms": int((time.time() - t0) * 1000)})


def call_tool(ws: Workspace, name: str, args: dict, *,
              shell_timeout: int = 120) -> str:
    """执行一个本地工具，返回 JSON 字符串（永不抛异常）。"""
    try:
        if name == "read":
            return _read_lines(ws, args)
        if name == "glob":
            return _glob(ws, args)
        if name == "grep":
            return _grep(ws, args)
        if name == "write":
            return _write(ws, args)
        if name == "edit":
            return _edit(ws, args)
        if name == "shell":
            return _shell(ws, args, timeout=shell_timeout)
        web = call_web_tool(name, args)
        if web is not None:
            return web
        return _err(f"未知工具：{name}")
    except PermissionError as exc:
        return _err(str(exc))
    except FileNotFoundError as exc:
        return _err(str(exc))
    except Exception as exc:
        return _err(f"工具执行出错：{exc}")
