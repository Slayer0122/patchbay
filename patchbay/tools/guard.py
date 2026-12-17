"""工具的工作区边界与输出截断（只做纯本机路径判断，不依赖 web 层）。"""
from __future__ import annotations

import os

MAX_RESULT_CHARS = 20000


def _norm(path) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(str(path))))


def is_within(root: str, path: str) -> bool:
    """path 的真实路径是否在 root 之内（含等于 root）。"""
    try:
        r = _norm(root)
        p = _norm(path)
        return os.path.commonpath([r, p]) == r
    except (ValueError, OSError):
        return False


class Workspace:
    """一个 run 的工作区根。所有文件工具的路径解析都过这里。

    规则：
    - 相对路径相对工作区根解析；绝对路径只允许落在工作区根内；
    - 拒绝 `..` 越界、拒绝经符号链接/junction 逃逸到根外；
    - 不存在的目标用 realpath(strict=False) 判断其父目录是否仍在根内。
    """

    def __init__(self, root):
        raw = str(root or "").strip()
        if not raw:
            raise ValueError("未配置工具工作区（tools.workspace）")
        self.root = os.path.realpath(os.path.abspath(raw))
        if not os.path.isdir(self.root):
            raise ValueError(f"工具工作区不存在：{self.root}")

    def rel(self, path: str) -> str:
        try:
            return os.path.relpath(os.path.realpath(os.path.abspath(path)),
                                   self.root).replace("\\", "/")
        except ValueError:
            return str(path)

    def resolve(self, path: str = ".", *, must_exist: bool = False) -> str:
        raw = str(path if path not in (None, "") else ".").strip()
        if "\x00" in raw:
            raise ValueError("路径包含非法字符")
        if len(raw) >= 2 and raw[0] == raw[1] and raw[0] in ("\\", "/"):
            raise PermissionError("不允许使用网络共享路径")
        candidate = raw if os.path.isabs(raw) else os.path.join(self.root, raw)
        real = os.path.realpath(os.path.abspath(candidate))
        if not is_within(self.root, real):
            raise PermissionError(f"路径超出工作区范围：{raw}")
        if must_exist and not os.path.exists(real):
            raise FileNotFoundError(f"路径不存在：{raw}")
        return real


def truncate(text: str, max_chars: int = MAX_RESULT_CHARS) -> str:
    """截断工具结果，保留头部并注明被截断的字符数。"""
    s = str(text or "")
    limit = max(256, int(max_chars or MAX_RESULT_CHARS))
    if len(s) <= limit:
        return s
    note = f"\n…（结果过长已截断，原 {len(s)} 字符，仅保留前 {limit - 80} 字符）"
    return s[: max(0, limit - len(note))] + note
