"""赞助名单：docs/sponsors.json 是唯一数据源。

应用内「赞助」面板（GET /api/sponsors）与 docs/SPONSORS.md 的名单区块
都从这份 JSON 生成，加人只需要 `python tools/sponsors.py add`。
金额不落库：只存名字、档位、加入时间、留言和可选链接。
"""
from __future__ import annotations

import datetime as dt
import json
import re

from . import config

DATA = config.ROOT / "docs" / "sponsors.json"
PAGE = config.ROOT / "docs" / "SPONSORS.md"
BEGIN = "<!-- sponsors:begin -->"
END = "<!-- sponsors:end -->"


def _blank() -> dict:
    return {"updated": "", "page": "", "links": [], "supporters": []}


def load() -> dict:
    """读名单；文件缺失返回空结构，JSON 坏了直接抛错，避免静默丢名单。"""
    try:
        raw = json.loads(DATA.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _blank()
    except json.JSONDecodeError as exc:
        raise ValueError("docs/sponsors.json 不是合法 JSON：%s" % exc) from exc
    data = _blank()
    if isinstance(raw, dict):
        for key in data:
            if key in raw:
                data[key] = raw[key]
    data["links"] = [x for x in (data["links"] or [])
                     if isinstance(x, dict) and str(x.get("url") or "").strip()]
    data["supporters"] = [x for x in (data["supporters"] or [])
                          if isinstance(x, dict) and str(x.get("name") or "").strip()]
    return data


def save(data: dict) -> dict:
    data = dict(data)
    data["updated"] = dt.date.today().isoformat()
    DATA.parent.mkdir(parents=True, exist_ok=True)
    DATA.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    return data


def add(name: str, tier: str = "咖啡", since: str = "", url: str = "",
        message: str = "", data: dict | None = None) -> dict:
    """按名字插入或更新一位赞助者，写盘后返回新数据。"""
    name = (name or "").strip()
    if not name:
        raise ValueError("名字不能为空")
    data = dict(data or load())
    items = [dict(x) for x in (data.get("supporters") or [])]
    entry = {
        "name": name,
        "tier": (tier or "咖啡").strip(),
        "since": (since or dt.date.today().strftime("%Y-%m")).strip(),
        "url": (url or "").strip(),
        "message": (message or "").strip(),
    }
    for i, old in enumerate(items):
        if old.get("name") == name:
            merged = dict(old)
            merged.update({k: v for k, v in entry.items() if v})
            items[i] = merged
            break
    else:
        items.append(entry)
    data["supporters"] = items
    return save(data)


def _cell(text) -> str:
    return str(text or "").replace("|", "\\|").replace("\n", " ").strip()


def render_wall(data: dict | None = None) -> str:
    """生成 docs/SPONSORS.md 里的名单区块（含标记，便于整块替换）。"""
    data = data or load()
    items = data.get("supporters") or []
    if not items:
        return (BEGIN + "\n"
                "_还没有人。第一位赞助者的名字会出现在这里，"
                "也会出现在应用里的「赞助」面板。_\n" + END)
    rows = ["| 赞助者 | 档位 | 加入 | 留言 |", "|---|---|---|---|"]
    for it in items:
        label = _cell(it.get("name"))
        if str(it.get("url") or "").strip():
            label = "[%s](%s)" % (label, str(it["url"]).strip())
        rows.append("| %s | %s | %s | %s |" % (
            label, _cell(it.get("tier")), _cell(it.get("since")),
            _cell(it.get("message"))))
    rows += ["", "共 %d 位，按加入顺序排列。" % len(items)]
    return BEGIN + "\n" + "\n".join(rows) + "\n" + END


def sync_page(data: dict | None = None) -> bool:
    """把名单区块写回 docs/SPONSORS.md；没找到标记就返回 False。"""
    data = data or load()
    try:
        text = PAGE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    if BEGIN not in text or END not in text:
        return False
    new = re.sub(re.escape(BEGIN) + r".*?" + re.escape(END),
                 lambda _m: render_wall(data), text, flags=re.S)
    PAGE.write_text(new, encoding="utf-8")
    return True


def _cli() -> None:
    """命令行入口：python -m patchbay.sponsors add 张三 --tier 咖啡"""
    import argparse

    ap = argparse.ArgumentParser(prog="python -m patchbay.sponsors",
                                 description="Patchbay 赞助名单（docs/sponsors.json）")
    sub = ap.add_subparsers(dest="cmd")
    add_cmd = sub.add_parser("add", help="加一位赞助者（同名则更新）")
    add_cmd.add_argument("name")
    add_cmd.add_argument("--tier", default="咖啡", help="档位：咖啡 / 常驻 / 机房")
    add_cmd.add_argument("--since", default="", help="加入月份，默认当前月")
    add_cmd.add_argument("--url", default="", help="名字后面的链接（可选）")
    add_cmd.add_argument("--message", default="", help="愿意公开的一句话（可选）")
    sub.add_parser("list", help="打印当前名单")
    sub.add_parser("sync", help="只按 JSON 重刷 docs/SPONSORS.md")

    args = ap.parse_args()
    if args.cmd == "add":
        data = add(args.name, args.tier, args.since, args.url, args.message)
        print("已记录：%s（%s）" % (args.name, args.tier))
        print("赞助页：%s" % ("已更新" if sync_page(data) else "没找到名单标记，跳过"))
        return
    if args.cmd == "sync":
        print("赞助页：%s" % ("已更新" if sync_page() else "没找到名单标记"))
        return
    data = load()
    items = data.get("supporters") or []
    print("共 %d 位 · 更新于 %s" % (len(items), data.get("updated") or "未记录"))
    for it in items:
        print("  %s | %s | %s | %s" % (it.get("name"), it.get("tier"),
                                       it.get("since"), it.get("message") or "-"))
    if not items:
        print("（名单为空）")


if __name__ == "__main__":
    _cli()

