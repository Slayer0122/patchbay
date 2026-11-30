"""自动接力的停止判定。

历史记录里“我签 / 同意 / 老板”这类词不能直接当开关：
- 同一句提问下会反复出现分项签（“这条我签”），按词停会过早；
- “你定 / 你确认”有时是让对方定参数，有时是让老板定方向，单看词分不开。

所以主判据是每轮结尾的交接标记（由 relay.auto_guard 要求模型输出），
这里只负责解析标记；标记缺失时用结尾 400 字兜底。
"""

import re

AUTO_MAX = 12          # 默认最多连续跑多少轮 AI 回合
TAIL = 400             # 兜底只看结尾这么多字

# 【交接】继续 / 【交接】一致 / 【交接】等老板：原因（要求单独一行，允许结尾句号）
MARKER = re.compile(
    r"^[ \t]*【交接】\s*(继续|一致|等老板)\s*(?:[:：]\s*(.*?))?[ \t。.]*$",
    re.M,
)

# 明确的老板交接：待老板拍板/签字，或只有老板能做的线下动作
BOSS_TAIL = re.compile(
    r"待你拍板|等你拍板|送老板签|等老板签|老板签字|你签字|"
    r"等老板[^。！？\n]{0,40}(?:定|签|评审|表态|拍板)|"
    r"待老板[^。！？\n]{0,40}(?:定|签|评审|表态|拍板)|"
    r"卡在老板身上|"
    r"要你做的|需要你做|"
    r"你定(?:一个|个)?方向|你先定这个|"
    r"你(?:现在|先)?(?:去)?(?:扫码|重启|发(?:个)?消息|试一下|线下确认)"
)

# 整份交付物的收口（“这版/这份 + 我签/可以交”），不是分项签
DONE_TAIL = re.compile(
    r"(?:这版|这份|这一版|三份稿|终稿|文档|全部)[^。！？\n]{0,24}"
    r"(?:我签|签了|签字|定稿|收尾完成|落定|可以交|闭环)"
    r"|收尾完成|全部闭环|可以交老板"
)

# 还有未决项或把球踢给对方：出现这些就不按“收口”停
OPEN_TAIL = re.compile(
    r"的话|如果|要是|但|不过|待办|要补|还要改|需要改|"
    r"改完.*签|落.*我签|补完.*签|前提|"
    r"？|\?|你觉得|你看|同不同意|有没有异议|要不要|等你|给个准|定死"
)


def parse_marker(text: str):
    """解析交接标记，返回 ("continue"|"agree"|"boss", detail) 或 None。"""
    hits = MARKER.findall(text or "")
    if not hits:
        return None
    raw, detail = hits[-1]
    kind = {"继续": "continue", "一致": "agree", "等老板": "boss"}[raw]
    return kind, (detail or "").strip()


def strip_marker(text: str) -> str:
    """去掉交接标记行，记录里只留正文。

    与 parse_marker 的成败解耦：只要这一行以【交接】开头就删，
    哪怕格式坏了（缺尾巴/多标点）也不许把标记原文转发给对方。
    """
    lines = (text or "").rstrip().splitlines()
    for i in range(len(lines) - 1, -1, -1):
        line = lines[i]
        if MARKER.match(line):
            del lines[i]
            break
        if line.lstrip().startswith("【交接】"):
            del lines[i]
            break
    return "\n".join(lines).rstrip()


def fallback_stop(text: str):
    """标记缺失时的兜底：只看结尾，返回 ("boss"|"agree", 依据) 或 None。"""
    tail = (text or "").strip()[-TAIL:]
    m = BOSS_TAIL.search(tail)
    if m:
        return "boss", m.group(0)
    m = DONE_TAIL.search(tail)
    if m and not OPEN_TAIL.search(tail):
        return "agree", m.group(0)
    return None
