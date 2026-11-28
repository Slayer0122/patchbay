"""记忆库：角色复盘记录 + 项目笔记（不注入发言）。

文件故意放在项目根的 memory/ 下，方便直接编辑和版本管理：
    memory/agents/doubao.md
    memory/agents/workbuddy.md
    memory/projects/default.md
"""
from __future__ import annotations

import os
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MEMORY_ROOT = os.path.join(ROOT, "memory")
DEFAULT_PROJECT = "default"
PERSONA_NAMES = {"doubao": "小林", "workbuddy": "小陈"}
LIMIT = 30000

_DOUBAO = """# 小林

## 成长记录
"""

_WORKBUDDY = """# 小陈

## 成长记录
"""

_PROJECT = """# 项目共享记忆

- 项目：默认
- 约束：
- 已达成共识：
- 未解问题：
- 术语：

## 纪要
"""


def _path(kind: str, name: str) -> str:
    if kind == "agents":
        return os.path.join(MEMORY_ROOT, "agents", f"{name}.md")
    if kind == "projects":
        return os.path.join(MEMORY_ROOT, "projects", f"{name}.md")
    raise ValueError("unknown memory kind")


def _write_if_missing(path: str, text: str):
    if os.path.exists(path):
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def ensure():
    _write_if_missing(_path("agents", "doubao"), _DOUBAO)
    _write_if_missing(_path("agents", "workbuddy"), _WORKBUDDY)
    _write_if_missing(_path("projects", DEFAULT_PROJECT), _PROJECT)


def read(kind: str, name: str) -> str:
    try:
        with open(_path(kind, name), encoding="utf-8") as f:
            return f.read()
    except Exception:
        return ""


def write(kind: str, name: str, text: str) -> bool:
    text = text or ""
    if len(text) > LIMIT:
        raise ValueError(f"记忆超过 {LIMIT} 字符上限")
    path = _path(kind, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return True


def digest(kind: str, name: str) -> str:
    """读取压缩版本：保留前 900 字，尾部只带最近记录。"""
    text = read(kind, name).strip()
    if not text:
        return "（暂无）"
    marker = "## 成长记录"
    if marker in text:
        head, tail = text.split(marker, 1)
        tail = tail.strip()
        if not tail:
            return head.strip()[:900]
        return (head.strip()[:900] + "\n" + marker + "（最近）\n" + tail[-500:]).strip()
    if len(text) <= 1600:
        return text
    # 项目记忆没有成长记录段，纪要追加在末尾：头尾各留一半，避免新结论被截掉
    return text[:800].rstrip() + "\n…（略）…\n" + text[-800:].lstrip()


def append_growth(name: str, title: str, text: str):
    """把一次复盘追加到角色成长记录。"""
    body = (text or "").strip()
    if not body:
        return
    path = _path("agents", name)
    ensure()
    try:
        with open(path, encoding="utf-8") as f:
            current = f.read()
    except Exception:
        current = ""
    if "## 成长记录" not in current:
        current = current.rstrip() + "\n\n## 成长记录\n"
    stamp = time.strftime("%Y-%m-%d %H:%M")
    line = f"\n### {stamp} · {title or '未命名'}\n{body[:1200]}\n"
    with open(path, "w", encoding="utf-8") as f:
        f.write(current.rstrip() + line)
