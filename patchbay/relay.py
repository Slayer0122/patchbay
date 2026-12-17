"""接力：两个 harness 轮流把对方的原话接下去，不注入任何提示词。"""

import os
import re
import threading
import time

from .store import RunStore, driver_for

PERSONA_NAME = {"doubao": "小林", "workbuddy": "小陈"}


def role_guard(name: str) -> str:
    """接力时给 harness 的身份约束，避免它把回答写成多角色对话。"""
    who = PERSONA_NAME.get(name, name)
    return (
        f"〔身份约束：你是「{who}」。只以{who}的第一人称发言，"
        "不要扮演、代写或续写其他角色，不要把内容写成多角色对话；"
        "对话里只有小陈和小林两个人。〕"
    )


def auto_guard() -> str:
    """自动模式下的交接标记：停止判定只认这最后一行。"""
    return (
        "〔自动接力：整条回复的最后一行必须单独写交接标记，三选一，不要写别的：\n"
        "【交接】继续 —— 还有需要对方回答或处理的事；\n"
        "【交接】一致 —— 这一版你已经认可，没有未决项；\n"
        "【交接】等老板：<一句话说明要老板定什么> —— 需要老板拍板，或只有老板能做的事。\n"
        "标记必须放在所有正文、文件块之后，作为最后一行。〕"
    )


# 模型偶尔会把注入的身份约束原样回显，输出落盘前统一删掉
_GUARD = re.compile(r"〔身份约束：[^〕]{0,500}〕\s*", re.S)


def strip_guard(text: str) -> str:
    """删掉输出里的身份约束段，避免回显进 Patchbay 记录。"""
    return _GUARD.sub("", text or "").rstrip()


# @点名：只认句首，跳过研讨协议直接单聊。支持 @小林 / @小陈 / @豆包 / @WorkBuddy / @doubao / @wb
_MENTION = re.compile(r"^\s*[@＠]\s*(workbuddy|doubao|豆包|wb|小林|小陈)\s*[:：,，]?\s*", re.I)
_ALIASES = {
    "小林": "doubao", "豆包": "doubao", "doubao": "doubao",
    "小陈": "workbuddy", "workbuddy": "workbuddy", "wb": "workbuddy",
}


def parse_mention(text: str):
    """返回 (目标, 去掉 mention 后的正文)；没有点名则 (None, 原文)。"""
    raw = text or ""
    m = _MENTION.match(raw)
    if not m:
        return None, raw
    return _ALIASES[m.group(1).lower()], raw[m.end():]


def other(name: str) -> str:
    """派对家：豆包 ↔ WorkBuddy。"""
    return "workbuddy" if name.lower() == "doubao" else "doubao"


class _ThreadLocalCache:
    """适配器缓存按线程隔离：page/playwright 句柄不能跨线程复用。

    每条 lane 一个常驻线程，因此等价于按 lane 持有；旧路径只有 Worker 一个线程。
    """

    def __init__(self):
        self._local = threading.local()

    def _d(self) -> dict:
        d = getattr(self._local, "d", None)
        if d is None:
            d = {}
            self._local.d = d
        return d

    def __contains__(self, key):
        return key in self._d()

    def __getitem__(self, key):
        return self._d()[key]

    def __setitem__(self, key, value):
        self._d()[key] = value

    def get(self, key, default=None):
        return self._d().get(key, default)

    def pop(self, key, default=None):
        return self._d().pop(key, default)

    def clear(self):
        self._d().clear()


_CACHE = _ThreadLocalCache()


def get_adapter(name: str, driver: str = ""):
    """同一线程内同一 (槽位, driver) 只建一个实例（跨线程各持一份）。

    driver 为空时按位置推断默认值——老档案与既有调用方因此不用改。
    缓存 key 是 (name, driver) 二元组：槽位在「场与场之间」可能换 driver，
    只按名字缓存会拿到上一场的旧实例（表现为「配置改了没生效」且不报错）。
    """
    name = name.lower()
    driver = driver or driver_for(name)
    key = (name, driver)
    if key in _CACHE:
        return _CACHE[key]
    if driver == "openai":
        from .adapters.openai import OpenAIAdapter
        ad = OpenAIAdapter(name=name)
    elif driver == "cdp:doubao":
        # 只走桌面版：网页版对本地项目会话没有输入框，静默降级只会制造假故障。
        # 需要网页版调试时显式设 PB_DOUBAO_WEB=1。
        if os.environ.get("PB_DOUBAO_WEB") == "1":
            from .adapters.doubao import DoubaoAdapter
            ad = DoubaoAdapter()
        else:
            from .adapters.doubao_desk import DoubaoDeskAdapter
            ad = DoubaoDeskAdapter()
    elif driver == "cdp:workbuddy":
        from .adapters.workbuddy import WorkBuddyAdapter
        ad = WorkBuddyAdapter()
    else:
        raise ValueError(f"未知 driver：{driver}")
    # 槽位名（左/右 · 小林/小陈）跟位置走，不跟 driver 走：
    # 右槽选豆包桌面端、左槽选 WorkBuddy 桌面端时，适配器产出的回合必须归到当前槽位，
    # 否则存盘/上下文会写错 lane。只有 openai 之前按 name 传了槽位。
    try:
        ad.name = name
    except Exception:
        pass
    _CACHE[key] = ad
    return ad


def drop_adapter(name: str, driver: str = ""):
    """丢掉某槽位某 driver 的缓存实例（换通道/重建连接时用）。"""
    name = name.lower()
    if driver:
        return _CACHE.pop((name, driver), None)
    dropped = None
    for key in list(_CACHE._d().keys()):
        if isinstance(key, tuple) and key and key[0] == name:
            dropped = _CACHE.pop(key, None)
    return dropped


def run(a: str, b: str, seed: str, hops: int, timeout: int, root: str):
    store = RunStore(root)
    ad_a = get_adapter(a)
    ad_b = get_adapter(b)

    ok_a, why_a = ad_a.ready()
    ok_b, why_b = ad_b.ready()
    if not ok_a or not ok_b:
        print(f"自检失败：{a}={why_a} / {b}={why_b}")
        return 1

    state = {"run_id": store.run_id, "a": a, "b": b, "seed": seed, "hops": hops, "started": time.strftime("%Y-%m-%dT%H:%M:%S")}
    with open(os.path.join(store.dir, "state.json"), "w", encoding="utf-8") as f:
        import json
        json.dump(state, f, ensure_ascii=False, indent=2)

    prompt = seed
    speakers = [ad_a, ad_b]
    last = seed
    for i in range(hops):
        sp = speakers[i % 2]
        turn = sp.ask(last, timeout)
        store.save(turn)
        print(f"[{turn.id}] {sp.name:10s} {turn.status:8s} {turn.duration_ms:6d}ms  {turn.output[:80].replace(chr(10), ' ')}")
        if turn.status != "ok":
            print(f"停在 {sp.name}：{turn.status} / {turn.extra.get('reason', '')}")
            return 2
        last = turn.output

    print(f"\n完成 {hops} 跳，产物：{store.dir}")
    return 0
