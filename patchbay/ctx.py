"""ctx.py —— 上下文真源（JSONL）与视图构建。

对照 `docs/HARNESS-V2-SPEC.md` §4.2–§4.5：

- 记录类型 `run` / `sys` / `msg` / `fold` / `unfold` / `fork`，未知类型读取时跳过并告警；
- `build_view(records)` 是**纯函数**：只由记录列表决定视图，不读文件、不读时钟、
  不拼 run_id / 槽位名 / driver 名等任何动态内容（C1 字节稳定）；
- `fold` 只加记录、不动原文，`unfold` 是纯视图操作（C2 压缩可逆）；
- 只追加，尾部半行丢弃并告警、不重写文件（C3）；
- 不做滑窗截断、不做预算保护：视图不设上限。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from datetime import datetime

FORMAT_VERSION = 1

#: 槽位是位置，不是 driver：左槽 = doubao 那一列，右槽 = workbuddy 那一列。
SLOTS = ("left", "right")
SLOT_OF_LANE = {"doubao": "left", "workbuddy": "right"}
LANE_OF_SLOT = {"left": "doubao", "right": "workbuddy"}

KNOWN_TYPES = ("run", "sys", "msg", "fold", "unfold", "fork")
ROLES = ("user", "assistant", "system")
ORIGINS = ("host", "peer", "self", "fork")

_ID_RE = re.compile(r"(\d+)")


# ---------------------------------------------------------------- 小工具


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def slot_of(which: str) -> str:
    """把 `left` / `right` / lane 名统一成槽位名。"""
    key = str(which or "").strip()
    if key in SLOTS:
        return key
    slot = SLOT_OF_LANE.get(key)
    if slot:
        return slot
    raise ValueError(f"未知槽位：{which!r}（只接受 left / right / doubao / workbuddy）")


def lane_of(which: str) -> str:
    return LANE_OF_SLOT[slot_of(which)]


def ctx_dir(run_dir: str) -> str:
    return os.path.join(run_dir, "ctx")


def ctx_path(run_dir: str, which: str, *, legacy: bool = False) -> str:
    """ctx 文件路径。v2.2 起按位置命名（`left.jsonl` / `right.jsonl`）。

    `legacy=True` 时，若按位置命名的文件不存在，则回退读老的 `<lane>.jsonl`
    （只读兼容，调用方不得改写老文件）。
    """
    slot = slot_of(which)
    path = os.path.join(ctx_dir(run_dir), f"{slot}.jsonl")
    if legacy and not os.path.exists(path):
        old = os.path.join(ctx_dir(run_dir), f"{LANE_OF_SLOT[slot]}.jsonl")
        if os.path.exists(old):
            return old
    return path


def _id_num(value) -> int:
    """`m00007` / `0007` → 整数；取不到返回 -1。"""
    m = _ID_RE.search(str(value or ""))
    if not m:
        return -1
    try:
        return int(m.group(1))
    except ValueError:
        return -1


def _as_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------- 记录构造


def make_run(*, run_id: str, lane: str, layers=None, created_at: str = "",
             parent_run: str = "", fork_seq=None, model: str = "",
             key_env: str = "", upstream: str = "") -> dict:
    """`run` 记录：文件首行，且只有一条。"""
    return {
        "v": FORMAT_VERSION,
        "t": "run",
        "run_id": str(run_id or ""),
        "lane": str(lane or ""),
        "layers": list(layers or []),
        "created_at": str(created_at or now_iso()),
        "parent_run": str(parent_run or ""),
        "fork_seq": fork_seq if isinstance(fork_seq, int) else None,
        "model": str(model or ""),
        "key_env": str(key_env or ""),
        "upstream": str(upstream or ""),
    }


def make_sys(*, epoch: int, text: str, at: str = "") -> dict:
    """`sys` 记录：一个 epoch 一条；同 epoch 内每轮发送的字节必须完全相同。"""
    body = str(text or "")
    return {
        "v": FORMAT_VERSION,
        "t": "sys",
        "epoch": _as_int(epoch, 1),
        "at": str(at or now_iso()),
        "sha256": sha256_text(body),
        "text": body,
    }


def make_msg(*, id: str, epoch: int, content: str, role: str = "user",
             origin: str = "host", turn_id: str = "", at: str = "",
             opening: bool = False, status=None, finish_reason=None,
             usage=None, error_kind=None, layer=None) -> dict:
    """`msg` 记录。

    `status` / `finish_reason` / `usage` / `error_kind` / `layer` 只对 assistant 有意義；
    v2.3 起失败轮**不写** assistant 消息，这五个字段在 msg 层面恒为空，
    保留只是为了读 v2.2 老文件时能对齐 schema。
    """
    rec = {
        "v": FORMAT_VERSION,
        "t": "msg",
        "id": str(id),
        "epoch": _as_int(epoch, 1),
        "turn_id": str(turn_id or ""),
        "role": role if role in ROLES else "user",
        "origin": origin if origin in ORIGINS else "host",
        "content": str(content or ""),
        "at": str(at or now_iso()),
    }
    if origin == "host" and opening:
        rec["opening"] = True
    if rec["role"] == "assistant":
        rec["status"] = str(status or "ok")
        rec["finish_reason"] = str(finish_reason or "")
        rec["usage"] = usage if isinstance(usage, dict) else None
        rec["error_kind"] = str(error_kind or "")
        rec["layer"] = str(layer or "")
    return rec


def make_fold(*, block: str, start: str, end: str, summary: str,
              epoch: int, at: str = "", supersedes=None) -> dict:
    """`fold` 记录：一次压缩。原文一条不删，只在视图里替换成摘要。"""
    rng = [str(start), str(end)]
    return {
        "v": FORMAT_VERSION,
        "t": "fold",
        "block": str(block),
        "at": str(at or now_iso()),
        "epoch": _as_int(epoch, 1),
        "range": rng,
        "range_sha256": sha256_text(f"{rng[0]}\n{rng[1]}"),
        "summary": str(summary or ""),
        "supersedes": str(supersedes) if supersedes else None,
    }


def make_unfold(*, block: str, at: str = "", reason: str = "") -> dict:
    """`unfold` 记录：撤销一次折叠（纯视图操作）。"""
    return {
        "v": FORMAT_VERSION,
        "t": "unfold",
        "block": str(block),
        "at": str(at or now_iso()),
        "reason": str(reason or ""),
    }


def make_fork(*, parent_run: str, parent_seq=None, at: str = "") -> dict:
    """`fork` 记录：本文件由父 run 复制而来。"""
    return {
        "v": FORMAT_VERSION,
        "t": "fork",
        "parent_run": str(parent_run or ""),
        "parent_seq": parent_seq if isinstance(parent_seq, int) else None,
        "at": str(at or now_iso()),
    }


# ---------------------------------------------------------------- 读取


def loads(text: str) -> tuple[list[dict], list[str]]:
    """解析整份 JSONL。返回 (记录列表, 告警列表)。

    尾部半行（没有换行符收尾且解析失败）**丢弃并告警**；中间行损坏同样跳过并告警。
    两种情况都**不改写文件**（C3）。
    """
    raw = str(text or "").splitlines()
    last_nonempty = max((i for i, line in enumerate(raw) if line.strip()), default=-1)
    tail_ok = str(text or "").endswith("\n")
    records: list[dict] = []
    warnings: list[str] = []
    for i, line in enumerate(raw):
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except Exception as exc:  # noqa: BLE001 - 半行/坏行都要容错
            if i == last_nonempty and not tail_ok:
                warnings.append(f"文件尾部半行已丢弃（第 {i + 1} 行，{type(exc).__name__}）")
            else:
                warnings.append(f"第 {i + 1} 行损坏已跳过（{type(exc).__name__}）")
            continue
        if not isinstance(obj, dict):
            warnings.append(f"第 {i + 1} 行不是对象，已跳过")
            continue
        t = obj.get("t")
        if t not in KNOWN_TYPES:
            warnings.append(f"第 {i + 1} 行未知记录类型 {t!r}，已跳过")
            continue
        if _as_int(obj.get("v"), FORMAT_VERSION) != FORMAT_VERSION:
            warnings.append(f"第 {i + 1} 行格式版本 {obj.get('v')!r}，按 {FORMAT_VERSION} 读")
        records.append(obj)
    return records, warnings


def load(path: str) -> tuple[list[dict], list[str]]:
    """读一份 ctx 文件；不存在时返回空列表（不创建文件）。"""
    if not path or not os.path.isfile(path):
        return [], []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError as exc:
        return [], [f"读取失败：{exc}"]
    return loads(text)


def load_run(run_dir: str, which: str) -> tuple[list[dict], list[str]]:
    """按槽位读 ctx（含老文件名回退）。"""
    return load(ctx_path(run_dir, which, legacy=True))


def dump_line(record: dict) -> str:
    return json.dumps(record, ensure_ascii=False) + "\n"


def dump_records(records) -> str:
    return "".join(dump_line(r) for r in records)


# ---------------------------------------------------------------- 写入（只追加）


def append_records(path: str, records) -> int:
    """直接追加。调用方负责串行；store 场景请用 `append_ctx`。"""
    items = [r for r in (records or []) if isinstance(r, dict)]
    if not items:
        return 0
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        for rec in items:
            f.write(dump_line(rec))
    return len(items)


def append_ctx(run_dir: str, which: str, records) -> int:
    """C3：走既有 `_writer_for(store.dir)` 写线程，与 `turns/` 同级串行（FIFO）。"""
    from . import store as _store  # 延迟导入，避免与 store 形成循环依赖

    path = ctx_path(run_dir, which)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    w = _store._writer_for(run_dir)
    if threading.current_thread() is w.thread:
        return append_records(path, records)
    return w.submit(append_records, path, records)


def next_msg_id(records) -> str:
    """下一个 `msg` id（`m00001` 起，单调递增、永不复用）。"""
    top = 0
    for rec in records or []:
        if isinstance(rec, dict) and rec.get("t") == "msg":
            top = max(top, _id_num(rec.get("id")))
    return f"m{top + 1:05d}"


def next_epoch(records) -> int:
    top = 0
    for rec in records or []:
        if isinstance(rec, dict) and rec.get("t") == "sys":
            top = max(top, _as_int(rec.get("epoch"), 0))
    return top + 1


def next_block(records) -> str:
    """下一个 `fold` block id（`b1` 起）。"""
    top = 0
    for rec in records or []:
        if isinstance(rec, dict) and rec.get("t") == "fold":
            m = re.match(r"^b(\d+)$", str(rec.get("block") or ""))
            if m:
                top = max(top, int(m.group(1)))
    return f"b{top + 1}"


# ---------------------------------------------------------------- 视图（纯函数）


def _role(value) -> str:
    role = str(value or "")
    return role if role in ROLES else "user"


def build_view(records) -> tuple[list[dict], dict]:
    """把 ctx 记录算成「要发给模型的消息列表」。必须是纯函数。

    规则（§4.4，按顺序）：
    1. 取当前 epoch（最后一条 `sys` 的 epoch），早于该 epoch 的 `msg` 不进视图；
    2. 遍历 `msg`，被活跃 `fold` 覆盖的区间替换成一条摘要消息
       （role 沿用区间内最后一条 assistant 的 role，没有就用 `user`）；
    3. 已被 `unfold` 的 block 不再覆盖；
    4. 前缀 `sys` 恒定放最前；
    5. 不做滑窗截断；6. 不做预算保护。
    """
    diag = {
        "epoch": 0,
        "sys_sha256": "",
        "count": 0,
        "sys_chars": 0,
        "msg_chars": 0,
        "chars": 0,
        "folds": [],
        "ids": [],
        "skipped_epoch": 0,
        "warnings": [],
    }

    good: list[dict] = []
    for rec in records or []:
        if not isinstance(rec, dict):
            continue
        t = rec.get("t")
        if t not in KNOWN_TYPES:
            diag["warnings"].append(f"未知记录类型 {t!r}，已跳过")
            continue
        good.append(rec)

    # 1. 当前 epoch = 最后一条 sys 的 epoch
    sys_rec = None
    for rec in good:
        if rec.get("t") == "sys":
            sys_rec = rec
    epoch = None
    if sys_rec is not None:
        epoch = _as_int(sys_rec.get("epoch"), 1)
        diag["epoch"] = epoch
        sys_text = str(sys_rec.get("text") or "")
        diag["sys_sha256"] = str(sys_rec.get("sha256") or sha256_text(sys_text))
        if sys_rec.get("sha256") and str(sys_rec.get("sha256")) != sha256_text(sys_text):
            diag["warnings"].append("sys.text 与 sys.sha256 不一致")
    else:
        diag["warnings"].append("没有 sys 记录，视图无系统提示词")

    msgs: list[dict] = []
    for rec in good:
        if rec.get("t") != "msg":
            continue
        if epoch is not None and _as_int(rec.get("epoch"), epoch) != epoch:
            diag["skipped_epoch"] += 1
            continue
        msgs.append(rec)

    # 3. 活跃 fold：被 supersedes 或被 unfold 的不再生效
    active: dict[str, dict] = {}
    for rec in good:
        t = rec.get("t")
        if t == "fold":
            block = str(rec.get("block") or "")
            if not block:
                diag["warnings"].append("fold 缺 block，已忽略")
                continue
            sup = rec.get("supersedes")
            if sup:
                active.pop(str(sup), None)
            active[block] = rec
        elif t == "unfold":
            active.pop(str(rec.get("block") or ""), None)

    ranges: list[tuple[int, int, str, dict]] = []
    for block, rec in active.items():
        fe = rec.get("epoch")
        if epoch is not None and fe is not None and _as_int(fe, epoch) != epoch:
            continue  # 属于旧 epoch 的折叠，对当前视图无意义
        rng = rec.get("range")
        if not isinstance(rng, list) or len(rng) != 2:
            diag["warnings"].append(f"fold {block} 的 range 不合法，已忽略")
            continue
        lo, hi = _id_num(rng[0]), _id_num(rng[1])
        if lo < 0 or hi < lo:
            diag["warnings"].append(f"fold {block} 的 range 无法解析，已忽略")
            continue
        ranges.append((lo, hi, block, rec))
    ranges.sort(key=lambda item: (item[0], item[1]))

    nums = [_id_num(m.get("id")) for m in msgs]
    covered: list[tuple[str, dict] | None] = [None] * len(msgs)
    last_hi = -2
    for lo, hi, block, rec in ranges:
        if lo <= last_hi:
            diag["warnings"].append(f"fold {block} 与前一个折叠区间重叠，已忽略")
            continue
        last_hi = hi
        cover = (block, rec)
        hit = False
        for i, n in enumerate(nums):
            if n >= 0 and lo <= n <= hi:
                covered[i] = cover
                hit = True
        if not hit:
            diag["warnings"].append(f"fold {block} 未覆盖当前 epoch 的任何消息")

    # 4. 前缀 sys 恒定放最前
    view: list[dict] = []
    ids: list[str] = []
    if sys_rec is not None:
        sys_text = str(sys_rec.get("text") or "")
        view.append({"role": "system", "content": sys_text})
        ids.append("sys")
        diag["sys_chars"] = len(sys_text)

    i = 0
    total = len(msgs)
    while i < total:
        cur = covered[i]
        if cur is None:
            rec = msgs[i]
            content = str(rec.get("content") or "")
            view.append({"role": _role(rec.get("role")), "content": content})
            ids.append(str(rec.get("id") or ""))
            diag["msg_chars"] += len(content)
            i += 1
            continue
        block, fold_rec = cur
        j = i + 1
        has_assistant = _role(msgs[i].get("role")) == "assistant"
        while j < total and covered[j] is cur:
            if _role(msgs[j].get("role")) == "assistant":
                has_assistant = True
            j += 1
        summary = str(fold_rec.get("summary") or "")
        view.append({"role": "assistant" if has_assistant else "user", "content": summary})
        ids.append(f"fold:{block}")
        diag["msg_chars"] += len(summary)
        diag["folds"].append(block)
        i = j

    diag["count"] = len(view)
    diag["ids"] = ids
    diag["chars"] = diag["sys_chars"] + diag["msg_chars"]
    return view, diag


def view_sha256(view) -> str:
    """C1 的判据：同一份视图序列化后的 sha256。"""
    return sha256_text(json.dumps(list(view), ensure_ascii=False, sort_keys=True))


def view_text(view) -> str:
    """把视图折成纯文本（R2 统计字数 / 非 openai 通路的兜底形态）。"""
    parts = []
    for msg in view or []:
        if not isinstance(msg, dict):
            continue
        parts.append(f"[{msg.get('role')}]\n{msg.get('content')}")
    return "\n\n".join(parts)


# ---------------------------------------------------------------- fork


def copy_for_fork(parent_path: str, child_path: str, *, parent_run: str = "",
                  parent_seq=None, at: str = "") -> dict:
    """A14：子 run 的 ctx 以父 run 到 fork 点（含）为止的**原始字节**开头，再追加 `fork` 记录。

    结构记录（run / sys / fold / unfold / fork）原样带过去；`msg` 只带
    `turn_id` 序号 ≤ `parent_seq` 的那部分，`turn_id` 为空的（如开场消息）也带。
    返回 {"kept": n, "dropped": m}。
    """
    kept: list[str] = []
    dropped = 0
    if parent_path and os.path.isfile(parent_path):
        with open(parent_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f.read().splitlines():
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except Exception:  # noqa: BLE001 - 半行不带到子 run
                    dropped += 1
                    continue
                if obj.get("t") == "msg" and isinstance(parent_seq, int):
                    tid = str(obj.get("turn_id") or "")
                    n = _id_num(tid)
                    if tid and n >= 0 and n > parent_seq:
                        dropped += 1
                        continue
                kept.append(line)
    parent = os.path.dirname(os.path.abspath(child_path))
    os.makedirs(parent, exist_ok=True)
    with open(child_path, "w", encoding="utf-8", newline="\n") as f:
        for line in kept:
            f.write(line + "\n")
        f.write(dump_line(make_fork(parent_run=parent_run, parent_seq=parent_seq, at=at)))
    return {"kept": len(kept), "dropped": dropped}
