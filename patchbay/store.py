"""RunStore：回合落盘 + 人读流水。"""

import hashlib
import json
import logging
import os
import queue
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime

_RUN_ID_LOCK = threading.Lock()
_RUN_ID_STAMP = ""
_RUN_ID_SEQ = 0
LANES = ("doubao", "workbuddy")
# 一个槽能选的 driver（SPEC §3.5）。cdp:* 驱客户端会话，openai 走内置模型 HTTP。
DRIVERS = ("cdp:doubao", "cdp:workbuddy", "openai")
DRIVER_DEFAULT = {"doubao": "cdp:doubao", "workbuddy": "cdp:workbuddy"}
_WRITE_LOCK = threading.Lock()
_PATCH_LOCK = threading.Lock()
_PATCH_PENDING = {}
_WRITERS = {}
_WRITERS_LOCK = threading.Lock()


class SnapshotFrozen(Exception):
    """快照冻结后的写入被拒绝。"""


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _sha256(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def fork_enabled() -> bool:
    """分叉/合并特性总开关；默认关闭，老路径行为不变。"""
    return (os.environ.get("PB_FORK") or "").strip() == "1"


def _new_run_id(root: str) -> str:
    """PB_FORK=1 时的 run_id：秒级时间 + 三位毫秒 + 同毫秒递增序号。"""
    global _RUN_ID_STAMP, _RUN_ID_SEQ
    with _RUN_ID_LOCK:
        now = time.time()
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + f"-{int(now * 1000) % 1000:03d}"
        if stamp != _RUN_ID_STAMP:
            _RUN_ID_STAMP = stamp
            _RUN_ID_SEQ = 0
        while True:
            _RUN_ID_SEQ += 1
            rid = f"{stamp}-{_RUN_ID_SEQ}"
            if not os.path.isdir(os.path.join(root, "runs", rid)):
                return rid


@dataclass
class RunMeta:
    """4.2 的 meta.json；旧 run 缺文件时按 discuss / 无父 / running 默认。"""

    run_id: str
    kind: str = "discuss"
    parent_id: str | None = None
    fork_seq: int | None = None
    origin_lane: str | None = None
    state: str = "running"
    topic: str = ""
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "kind": self.kind,
            "parent_id": self.parent_id,
            "fork_seq": self.fork_seq,
            "origin_lane": self.origin_lane,
            "state": self.state,
            "topic": self.topic,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    def save(self, run_dir: str):
        with open(os.path.join(run_dir, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, ensure_ascii=False, indent=2)

    @classmethod
    def load(cls, run_dir: str, run_id: str) -> "RunMeta":
        try:
            with open(os.path.join(run_dir, "meta.json"), encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        return cls(
            run_id=run_id,
            kind=str(raw.get("kind") or "discuss"),
            parent_id=raw.get("parent_id") or None,
            fork_seq=raw.get("fork_seq") if isinstance(raw.get("fork_seq"), int) else None,
            origin_lane=raw.get("origin_lane") or None,
            state=str(raw.get("state") or "running"),
            topic=str(raw.get("topic") or ""),
            created_at=str(raw.get("created_at") or ""),
            updated_at=str(raw.get("updated_at") or ""),
        )


def _builtin_configured(builtin=None) -> bool:
    """builtin 是否已配：显式传值优先，否则看当前配置的 base_url 是否非空。"""
    if builtin is not None:
        if isinstance(builtin, dict):
            return bool(str(builtin.get("base_url") or "").strip())
        return bool(builtin)
    try:
        from . import config, gateway
        if str(getattr(config, "BUILTIN_BASE_URL", "") or "").strip():
            return True
        return bool(gateway.enabled())
    except Exception:
        try:
            from . import config
            return bool(str(getattr(config, "BUILTIN_BASE_URL", "") or "").strip())
        except Exception:
            return False


def driver_for(lane: str, explicit: str = "", builtin=None,
               honor_config: bool = True) -> str:
    """一个槽的 driver：显式合法值优先；否则按位置默认。

    配置影响默认 driver 只发生在「新建会话的输入没有指定 driver」时（SPEC §6.6）：
    右槽（workbuddy）在 builtin 已配置（或内置网关启用）时默认 openai。
    对已经落盘的旧档案（bind.json 缺 driver）读回时必须传 honor_config=False，
    固定用位置默认（cdp），不能因为后来改了配置就把旧 CDP 会话切成 openai
    （那会让旧会话换记忆载体、看不到历史）。读取不改写旧文件。
    """
    lane = str(lane or "").strip()
    explicit = str(explicit or "").strip()
    if explicit:
        if explicit in DRIVERS:
            return explicit
        logging.warning("未知 driver %r（槽 %s），按位置默认", explicit, lane)
    if honor_config and lane == "workbuddy" and _builtin_configured(builtin):
        return "openai"
    return DRIVER_DEFAULT.get(lane, "cdp:doubao")


def lane_driver(name: str, info: dict, builtin=None) -> str:
    """从 bind 结构（新式 lanes[] 或旧式 bind/dict）里读某个槽的 driver。"""
    for item in bind_lanes(info):
        if item.get("lane") == name:
            return driver_for(name, item.get("driver") or "", builtin=builtin)
    return driver_for(name, "", builtin=builtin)


def bind_lanes(info: dict, honor_config: bool = True) -> list:
    """把新式 lanes[] 或旧式 bind.{doubao,workbuddy} 统一成 lanes 列表。

    每项都带 driver：显式值合法就保留；缺失/非法按位置默认推断（不改写原文件）。
    honor_config=False 用于读取已落盘的旧档案：缺 driver 时固定按位置默认（cdp），
    不跟随当前 builtin/网关配置；新建会话的输入仍用默认 True。
    """
    if not isinstance(info, dict):
        return []
    raw = info.get("lanes")
    if isinstance(raw, list):
        lanes = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            lane = str(item.get("lane") or "").strip()
            if not lane:
                continue
            lanes.append({
                "lane": lane,
                "driver": driver_for(lane, item.get("driver") or "",
                                     honor_config=honor_config),
                "session_id": str(item.get("session_id") or item.get("id") or ""),
                "title": str(item.get("title") or ""),
            })
        return lanes
    old = info.get("bind")
    if not isinstance(old, dict):
        old = info if any(k in info for k in LANES) else {}
    lanes = []
    for lane in LANES:
        item = old.get(lane)
        if not isinstance(item, dict):
            item = {}
        lanes.append({
            "lane": lane,
            "driver": driver_for(lane, item.get("driver") or "",
                                 honor_config=honor_config),
            "session_id": str(item.get("session_id") or item.get("id") or ""),
            "title": str(item.get("title") or ""),
        })
    return lanes


def bind_sessions(info: dict) -> dict:
    """按 lane 折回旧式 {doubao: {id,title,driver}, workbuddy: {...}} 供既有读取方使用。"""
    out = {}
    for item in bind_lanes(info):
        out[item["lane"]] = {
            "id": item["session_id"],
            "title": item["title"],
            "driver": item["driver"],
        }
    return out


def load_bind(run_dir: str) -> dict:
    """读 bind.json 并规整为 4.4 结构；不迁移、不改写旧文件。

    已落盘档案里缺 driver 的 lane（v1.0.3 老档案）固定按位置默认 cdp，
    不随当前 builtin/网关配置切换（防旧 CDP 会话被静默切到 openai 丢上下文）。
    """
    try:
        with open(os.path.join(run_dir, "bind.json"), encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    ts = raw.get("ts")
    return {
        "topic": str(raw.get("topic") or ""),
        "at": str(raw.get("at") or ""),
        "ts": ts if isinstance(ts, (int, float)) else 0,
        "lanes": bind_lanes(raw, honor_config=False),
        "broadcast_shared": list(raw.get("broadcast_shared") or []),
    }


def verify_snapshot(path: str) -> dict:
    """重算快照内每轮 output 的 sha256；对不上说明有人绕过断言改过文件。"""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    for t in data.get("turns") or []:
        if _sha256(t.get("output", "")) != (t.get("sha256") or ""):
            raise SnapshotFrozen(
                f"快照校验失败：{os.path.basename(path)} seq={t.get('seq')}"
            )
    return data


def occupation_map(root: str) -> dict:
    """V1：活跃 run 的会话占用映射，key=(lane,session_id)，merged 不算占用。"""
    out = {}
    base = os.path.join(root, "runs")
    if not os.path.isdir(base):
        return out
    for name in sorted(os.listdir(base), reverse=True):
        d = os.path.join(base, name)
        if not os.path.isdir(d):
            continue
        meta = RunMeta.load(d, name)
        # disputed 仅为旧数据兼容（V2 新写入不产生该状态）
        if meta.state not in ("running", "frozen", "disputed"):
            continue
        for item in load_bind(d)["lanes"]:
            sid = str(item.get("session_id") or "").strip()
            if sid:
                out[f"{item['lane']}:{sid}"] = name
    return out


def _clean_title(raw: str, limit: int = 20) -> str:
    """把话题/首句压成一句短标题：去客套、去句末标点、超长截断。"""
    s = re.sub(r"\s+", " ", (raw or "").strip())
    s = re.sub(r"^(话题|标题)\s*[:：]\s*", "", s)
    s = re.sub(r"^(请|麻烦|帮我|帮忙|请问|能不能|可以|我想|我需要|给我)\s*", "", s)
    s = re.split(r"[。！？!?\n]", s)[0].strip(" ，,；;：:、…")
    return (s[:limit] + "…") if len(s) > limit else s


def _mark_incomplete(turn):
    """§5.5：失败轮在 extra.incomplete 留元数据，成功轮清掉它。"""
    if turn is None:
        return
    extra = getattr(turn, "extra", None)
    if not isinstance(extra, dict):
        extra = turn.extra = {}
    status = str(getattr(turn, "status", "") or "")
    if status == "ok":
        extra.pop("incomplete", None)
        return
    layer = str(getattr(turn, "layer", "") or "").strip()
    kind = str(getattr(turn, "error_kind", "") or "").strip()
    reason = str(extra.get("reason") or "")
    if not layer or not kind:
        try:
            from .adapters.base import error_kind_of, layer_of
            if not layer:
                layer = layer_of(status, reason)
            if not kind:
                kind = error_kind_of(status, reason)
            if not getattr(turn, "layer", ""):
                turn.layer = layer
            if not getattr(turn, "error_kind", ""):
                turn.error_kind = kind
        except Exception:
            pass
    if not isinstance(extra.get("incomplete"), dict):
        extra["incomplete"] = {
            "layer": layer,
            "error_kind": kind,
            "duration_ms": int(getattr(turn, "duration_ms", 0) or 0),
            "prompt": str(getattr(turn, "prompt", "") or ""),
        }


class RunStore:
    def __init__(self, root: str, run_id: str | None = None):
        self.root = root
        self.fork = fork_enabled()
        self._fresh = run_id is None
        self._lock = threading.Lock()
        self.run_id = run_id or (
            _new_run_id(root) if self.fork else time.strftime("%Y%m%d-%H%M%S")
        )
        self.dir = os.path.join(root, "runs", self.run_id)
        os.makedirs(os.path.join(self.dir, "turns"), exist_ok=True)
        os.makedirs(os.path.join(self.dir, "raw"), exist_ok=True)
        self.meta = None
        if self.fork:
            os.makedirs(os.path.join(self.dir, "snapshots"), exist_ok=True)
            os.makedirs(os.path.join(self.dir, "merges"), exist_ok=True)
            if self._fresh:
                now = _now_iso()
                self.meta = RunMeta(run_id=self.run_id, created_at=now, updated_at=now)
                self.meta.save(self.dir)
            else:
                # 读旧 run：缺 meta.json 就取默认值，不落盘改写
                self.meta = RunMeta.load(self.dir, self.run_id)
        # 重开旧 run（补抓/重发/恢复）时也要接着已有序号写，不能从 0 覆盖老回合
        self.n = self._last_seq()

    def _last_seq(self) -> int:
        d = os.path.join(self.dir, "turns")
        n = 0
        for name in os.listdir(d):
            m = re.match(r"^(\d+)", name)
            if m:
                n = max(n, int(m.group(1)))
        return n

    @staticmethod
    def _lane(turn) -> str:
        return turn.agent if turn.agent in LANES else "host"

    @staticmethod
    def _entry(tid, agent, status, ms, prompt, output) -> str:
        q = (prompt or "").strip()
        if len(q) > 2000:
            q = q[:2000] + "\n\n（已截断）"
        return (
            f"\n## [{tid}] {agent} · {status} · {ms} ms\n\n"
            f"**问：**\n\n{q}\n\n"
            f"**答：**\n\n{(output or '').strip()}\n\n"
        )

    def _transcript_path(self, lane: str | None = None) -> str:
        return os.path.join(
            self.dir,
            f"transcript.{lane}.md" if self.fork and lane else "transcript.md",
        )

    def _append_transcript(self, tid, lane, turn):
        # 整段一次写入并加锁：两条 lane 并发追加时不会字节交错
        chunk = self._entry(tid, turn.agent, turn.status, turn.duration_ms,
                            turn.prompt, turn.output)
        with _WRITE_LOCK:
            with open(self._transcript_path(lane), "a", encoding="utf-8") as f:
                f.write(chunk)

    def save(self, turn) -> str:
        _mark_incomplete(turn)
        if self.fork:
            w = _writer_for(self.dir)
            if threading.current_thread() is w.thread:
                return w.store._save_turn(turn)
            return w.submit(w.store._save_turn, turn)
        with self._lock:
            self.n += 1
            tid = f"{self.n:04d}"
            turn.id = tid
            path = os.path.join(self.dir, "turns", f"{tid}.json")
            payload = {
                "id": turn.id,
                "agent": turn.agent,
                "prompt": turn.prompt,
                "output": turn.output,
                "status": turn.status,
                "started_at": turn.started_at,
                "ended_at": turn.ended_at,
                "duration_ms": turn.duration_ms,
                "raw_ref": turn.raw_ref,
                "extra": turn.extra,
                "usage": turn.usage,
                "finish_reason": turn.finish_reason,
                "error_kind": turn.error_kind,
                "layer": turn.layer,
            }
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
        self._append_transcript(tid, None, turn)
        return path

    def _save_turn(self, turn) -> str:
        """写线程内执行：普通回合落盘 + 追加 lane 流水。"""
        _mark_incomplete(turn)
        lane = self._lane(turn)
        data = self._write_turn_local({
            "kind": "turn", "lane": lane, "agent": turn.agent,
            "prompt": turn.prompt, "output": turn.output,
            "status": turn.status, "ms": turn.duration_ms,
            "broadcast_id": (turn.extra or {}).get("broadcast_id"),
            "ts": turn.ended_at or _now_iso(),
            "raw_ref": turn.raw_ref, "extra": turn.extra,
            "usage": turn.usage, "finish_reason": turn.finish_reason,
            "error_kind": turn.error_kind, "layer": turn.layer,
        })
        tid = f"{data['seq']:04d}-{lane}"
        turn.id = tid
        self._append_transcript(tid, lane, turn)
        return os.path.join(self.dir, "turns", f"{tid}.json")

    def bind(self, info: dict):
        """记下这段 run 绑的是两边哪个会话（重启后靠它把历史和 harness 对上）。"""
        if not self.fork:
            # 老式（非 fork）run 也落规整结构：每槽带 driver，缺就按位置默认
            data = {
                "topic": str(info.get("topic") or ""),
                "at": str(info.get("at") or _now_iso()),
                "ts": info.get("ts") if isinstance(info.get("ts"), (int, float)) else int(time.time()),
                "lanes": bind_lanes(info),
                "broadcast_shared": list(info.get("broadcast_shared") or []),
            }
            with open(os.path.join(self.dir, "bind.json"), "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            return
        data = {
            "topic": str(info.get("topic") or ""),
            "at": str(info.get("at") or _now_iso()),
            "ts": info.get("ts") if isinstance(info.get("ts"), (int, float)) else int(time.time()),
            "lanes": bind_lanes(info),
            "broadcast_shared": list(info.get("broadcast_shared") or []),
        }
        with open(os.path.join(self.dir, "bind.json"), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        if self.meta is not None and self._fresh:
            self.meta.topic = data["topic"]
            self.meta.updated_at = _now_iso()
            self.meta.save(self.dir)

    def turn_path(self, tid: str) -> str:
        """按回合编号找落盘文件：兼容旧式 0001.json 与新式 0001-lane.json。"""
        path = os.path.join(self.dir, "turns", f"{tid}.json")
        if os.path.isfile(path):
            return path
        d = os.path.join(self.dir, "turns")
        for name in sorted(os.listdir(d)):
            if name.endswith(".json") and name.startswith(f"{tid}-"):
                return os.path.join(d, name)
        return path

    @property
    def patch_pending(self) -> int:
        with _PATCH_LOCK:
            return _PATCH_PENDING.get(os.path.abspath(self.dir), 0)

    def _patch_add(self, delta: int):
        key = os.path.abspath(self.dir)
        with _PATCH_LOCK:
            _PATCH_PENDING[key] = max(0, _PATCH_PENDING.get(key, 0) + delta)

    def _snapshot_dirs(self) -> list:
        dirs = [os.path.join(self.dir, "snapshots")]
        if self.meta is not None and self.meta.kind == "direct" and self.meta.parent_id:
            dirs.append(os.path.join(self.root, "runs", self.meta.parent_id, "snapshots"))
        return [d for d in dirs if os.path.isdir(d)]

    def _frozen(self, seq, lane) -> bool:
        """该 (seq, lane) 是否已被快照冻结（自己的或主线里指向本 run 的）。"""
        if not self.fork or not isinstance(seq, int) or seq <= 0:
            return False
        for d in self._snapshot_dirs():
            for name in sorted(os.listdir(d)):
                if not name.endswith(".json"):
                    continue
                try:
                    with open(os.path.join(d, name), encoding="utf-8") as f:
                        snap = json.load(f)
                except Exception:
                    continue
                src = snap.get("run_id")
                if src and src != self.run_id:
                    continue
                if snap.get("lane") and snap.get("lane") != lane:
                    continue
                if any(t.get("seq") == seq for t in snap.get("turns") or []):
                    return True
        return False

    def patch_turn(self, tid: str, *, output: str, status: str, extra: dict):
        """补抓：与 turn/结构记录走同一写线程，避免排到 merge 之后落盘。"""
        if self.fork:
            w = _writer_for(self.dir)
            if threading.current_thread() is w.thread:
                return w.store._patch_turn_local(tid, output, status, extra)
            return w.submit(w.store._patch_turn_local, tid, output, status, extra)
        return self._patch_turn_local(tid, output, status, extra)

    def _patch_turn_local(self, tid: str, output: str, status: str, extra: dict):
        """就地改一条已经落盘的回合（补抓文本用），不改回合编号。"""
        self._patch_add(1)
        try:
            path = self.turn_path(tid)
            with open(path, encoding="utf-8") as f:
                t = json.load(f)
            if self.fork:
                seq = t.get("seq")
                if not isinstance(seq, int):
                    m = re.match(r"^(\d+)", str(t.get("id") or tid))
                    seq = int(m.group(1)) if m else 0
                lane = t.get("lane") or (
                    t.get("agent") if t.get("agent") in LANES else "host"
                )
                if self._frozen(seq, lane):
                    raise SnapshotFrozen(f"{tid} 已冻结，拒绝补抓")
            t["output"] = output
            t["status"] = status
            if isinstance(extra, dict) and status == "ok":
                # 补抓/恢复成功：incomplete 元数据随成功一起消失（§5.6 4a）
                extra = dict(extra)
                extra.pop("incomplete", None)
            t["extra"] = extra
            if self.fork:
                t["sha256"] = _sha256(output)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(t, f, ensure_ascii=False, indent=2)
        finally:
            self._patch_add(-1)

    def records(self) -> list:
        """按 seq 读出全部回合（含 fork/merge/conclude 结构记录）。"""
        d = os.path.join(self.dir, "turns")
        items = []
        if not os.path.isdir(d):
            return items
        for name in sorted(x for x in os.listdir(d) if x.endswith(".json")):
            try:
                with open(os.path.join(d, name), encoding="utf-8") as f:
                    t = json.load(f)
            except Exception:
                continue
            t.setdefault("id", name[:-5])
            items.append(t)
        return items

    def _next_seq(self) -> int:
        """只允许写线程调用：内存计数器递增，不在锁里做 IO。"""
        self.n += 1
        return self.n

    def write_turn(self, record: dict, *, next_state: str | None = None,
                   seq: int | None = None) -> dict:
        """结构记录（fork/merge/conclude）的唯一写入口，状态约束见 SPEC 5.3。"""
        if not self.fork:
            raise SnapshotFrozen("PB_FORK 未开启，不写结构记录")
        w = _writer_for(self.dir)
        if threading.current_thread() is w.thread:
            return w.store._write_turn_local(record, next_state, seq)
        return w.submit(w.store._write_turn_local, record, next_state, seq)

    def _write_turn_local(self, record: dict, next_state: str | None = None,
                          seq: int | None = None) -> dict:
        """写线程内执行；seq 为空时由同一计数器 reserve。"""
        meta = RunMeta.load(self.dir, self.run_id)
        kind = record.get("kind") or "turn"
        if meta.state == "merged":
            raise SnapshotFrozen("merged run 不可再写")
        if meta.state == "frozen" and kind not in ("fork", "merge", "conclude"):
            raise SnapshotFrozen(f"frozen run 只允许 fork/merge/conclude，收到 {kind}")
        # disputed/chosen 仅为旧数据兼容：V2 新写入不产生 disputed，也不写 chosen
        if meta.state == "disputed" and not (
            kind == "conclude" or (kind == "merge" and record.get("chosen"))
        ):
            raise SnapshotFrozen(f"disputed run 只允许带 chosen 的 merge 或 conclude，收到 {kind}")
        if seq is None:
            seq = self._next_seq()
        lane = record.get("lane") or "host"
        out = record.get("output") or ""
        payload = {
            "seq": seq,
            "lane": lane,
            "kind": kind,
            "agent": record.get("agent") or "host",
            "prompt": record.get("prompt") or "",
            "output": out,
            "status": record.get("status") or "ok",
            "ms": int(record.get("ms") or 0),
            "broadcast_id": record.get("broadcast_id"),
            "fork_ref": record.get("fork_ref"),
            "ts": record.get("ts") or _now_iso(),
            "sha256": _sha256(out),
            "raw_ref": record.get("raw_ref") or "",
            "extra": record.get("extra") or {},
            "usage": record.get("usage"),
            "finish_reason": record.get("finish_reason") or "",
            "error_kind": record.get("error_kind") or "",
            "layer": record.get("layer") or "",
        }
        if kind == "merge" and record.get("chosen"):  # 旧数据兼容，V2 不再写
            payload["chosen"] = record["chosen"]
        path = os.path.join(self.dir, "turns", f"{seq:04d}-{lane}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        if next_state:
            meta.state = next_state
            meta.updated_at = _now_iso()
            meta.save(self.dir)
            self.meta = meta
        return payload

    def set_state(self, state: str):
        if self.fork:
            w = _writer_for(self.dir)
            if threading.current_thread() is w.thread:
                return w.store._set_state_local(state)
            return w.submit(w.store._set_state_local, state)
        return self._set_state_local(state)

    def _set_state_local(self, state: str):
        meta = RunMeta.load(self.dir, self.run_id)
        meta.state = state
        meta.updated_at = _now_iso()
        meta.save(self.dir)
        self.meta = meta

    def merge_path(self, seq: int) -> str:
        return os.path.join(self.dir, "merges", f"{seq:04d}-merge.json")

    def write_merge(self, seq: int, data: dict) -> str:
        if not self.fork:
            raise SnapshotFrozen("PB_FORK 未开启，不写 merge 记录")
        w = _writer_for(self.dir)
        if threading.current_thread() is w.thread:
            return w.store._write_merge_local(seq, data)
        return w.submit(w.store._write_merge_local, seq, data)

    def _write_merge_local(self, seq: int, data: dict) -> str:
        path = self.merge_path(seq)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        return path

    def read_merge(self, seq: int) -> dict:
        with open(self.merge_path(seq), encoding="utf-8") as f:
            return json.load(f)

    def _lane_turns(self, lane: str) -> list:
        d = os.path.join(self.dir, "turns")
        out = []
        if not os.path.isdir(d):
            return out
        for name in sorted(x for x in os.listdir(d) if x.endswith(".json")):
            try:
                with open(os.path.join(d, name), encoding="utf-8") as f:
                    t = json.load(f)
            except Exception:
                continue
            if t.get("kind") not in (None, "turn"):
                continue
            if (t.get("lane") or (t.get("agent") if t.get("agent") in LANES else "host")) != lane:
                continue
            out.append(t)
        return out

    def _write_turn_sha(self, seq, lane: str, digest: str):
        if not isinstance(seq, int) or seq <= 0:
            return
        path = self.turn_path(f"{seq:04d}")
        try:
            with open(path, encoding="utf-8") as f:
                t = json.load(f)
        except Exception:
            return
        if (t.get("lane") or lane) != lane or t.get("sha256") == digest:
            return
        t["sha256"] = digest
        with open(path, "w", encoding="utf-8") as f:
            json.dump(t, f, ensure_ascii=False, indent=2)

    def write_snapshot(self, fork_seq: int, lane: str, turns=None,
                       run_id: str | None = None) -> str:
        """冻结一侧产出（seq=fork 点）。补抓在途时拒绝，快照冻结后禁止再补抓。"""
        if not self.fork:
            raise SnapshotFrozen("PB_FORK 未开启，不写快照")
        w = _writer_for(self.dir)
        if threading.current_thread() is w.thread:
            return w.store._write_snapshot_local(fork_seq, lane, turns, run_id)
        return w.submit(w.store._write_snapshot_local, fork_seq, lane, turns, run_id)

    def _write_snapshot_local(self, fork_seq: int, lane: str, turns=None,
                              run_id: str | None = None) -> str:
        if self.patch_pending:
            raise SnapshotFrozen(
                f"补抓未完成（patch_pending={self.patch_pending}），拒绝冻结快照"
            )
        src_id = run_id or self.run_id
        frozen = []
        for t in (turns if turns is not None else self._lane_turns(lane)):
            out = str(t.get("output") or "")
            item = {
                "seq": t.get("seq"),
                "lane": t.get("lane") or lane,
                "agent": t.get("agent") or "",
                "status": t.get("status") or "",
                "ts": t.get("ts") or "",
                "output": out,
                "sha256": _sha256(out),
            }
            frozen.append(item)
            if src_id == self.run_id:
                self._write_turn_sha(item["seq"], item["lane"], item["sha256"])
        data = {
            "run_id": src_id,
            "fork_seq": fork_seq,
            "lane": lane,
            "frozen_at": _now_iso(),
            "turns": frozen,
        }
        path = os.path.join(self.dir, "snapshots", f"{fork_seq:04d}-{lane}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        verify_snapshot(path)
        return path

    def rebuild_transcript(self):
        """按 turns 目录重写人读流水；PB_FORK=1 时按 lane 分文件。"""
        if self.fork:
            w = _writer_for(self.dir)
            if threading.current_thread() is w.thread:
                return w.store._rebuild_transcript_local()
            return w.submit(w.store._rebuild_transcript_local)
        return self._rebuild_transcript_local()

    def _rebuild_transcript_local(self):
        d = os.path.join(self.dir, "turns")
        parts = []
        buckets = {}
        for name in sorted(x for x in os.listdir(d) if x.endswith(".json")):
            try:
                with open(os.path.join(d, name), encoding="utf-8") as f:
                    t = json.load(f)
            except Exception:
                continue
            if t.get("kind") not in (None, "turn"):
                continue
            entry = self._entry(
                t.get("id") or name[:-5], t.get("agent", ""), t.get("status", ""),
                t.get("ms", t.get("duration_ms", 0)), t.get("prompt", ""),
                t.get("output", ""),
            )
            parts.append(entry)
            if self.fork:
                lane = t.get("lane") or (
                    t.get("agent") if t.get("agent") in LANES else "host"
                )
                buckets.setdefault(lane, []).append(entry)
        if self.fork:
            for lane, items in buckets.items():
                with open(self._transcript_path(lane), "w", encoding="utf-8") as f:
                    f.write("".join(items))
        else:
            with open(self._transcript_path(), "w", encoding="utf-8") as f:
                f.write("".join(parts))

    @staticmethod
    def _title_for(meta: dict, run_dir: str, run_id: str) -> str:
        """标题优先级：话题 → 主持人记录的话题 → 首轮提问 → 文件编号。"""
        title = _clean_title(meta.get("topic", ""))
        if len(title) >= 2:
            return title
        td = os.path.join(run_dir, "turns")
        host = prompt = ""
        if os.path.isdir(td):
            names = [x for x in sorted(os.listdir(td)) if x.endswith(".json")][:3]
            for name in names:
                try:
                    with open(os.path.join(td, name), encoding="utf-8") as f:
                        t = json.load(f)
                except Exception:
                    continue
                if not host and t.get("agent") == "host":
                    host = _clean_title(t.get("output", ""))
                if not prompt and t.get("agent") != "host":
                    prompt = _clean_title(t.get("prompt", ""))
        for cand in (host, prompt, title):
            if len(cand) >= 2:
                return cand
        return run_id

    @staticmethod
    def list_runs(root: str, limit: int = 40):
        base = os.path.join(root, "runs")
        if not os.path.isdir(base):
            return []
        out = []
        for name in sorted(os.listdir(base), reverse=True):
            d = os.path.join(base, name)
            if not os.path.isdir(d):
                continue
            bind = load_bind(d)
            meta = RunMeta.load(d, name)
            md = os.path.join(d, "merges")
            merges = (len([x for x in os.listdir(md) if x.endswith(".json")])
                      if os.path.isdir(md) else 0)
            td = os.path.join(d, "turns")
            count = len([x for x in os.listdir(td) if x.endswith(".json")]) if os.path.isdir(td) else 0
            out.append({
                "run_id": name,
                "title": RunStore._title_for(
                    {"topic": meta.topic or bind["topic"]}, d, name),
                "topic": meta.topic or bind["topic"],
                "at": bind["at"],
                "ts": bind["ts"],
                "bind": bind_sessions(bind),
                "turns": count,
                "kind": meta.kind,
                "parent_id": meta.parent_id,
                "fork_seq": meta.fork_seq,
                "origin_lane": meta.origin_lane,
                "state": meta.state,
                "merges": merges,
            })
            if len(out) >= limit:
                break
        return out

    @staticmethod
    def append_auto_log(root: str, run_id: str, entry: dict):
        """auto.jsonl 只记决策日志，不参与状态恢复。"""
        if not run_id:
            return
        path = os.path.join(root, "runs", run_id, "auto.jsonl")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            pass

    @staticmethod
    def load_turns(root: str, run_id: str):
        d = os.path.join(root, "runs", run_id, "turns")
        if not os.path.isdir(d):
            return []
        items = []
        for name in sorted(os.listdir(d)):
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(d, name), encoding="utf-8") as f:
                    t = json.load(f)
            except Exception:
                continue
            if t.get("kind") not in (None, "turn"):
                continue
            seq = t.get("seq")
            items.append({
                "id": t.get("id") or (f"{seq:04d}" if isinstance(seq, int) else name[:-5]),
                "agent": t.get("agent", ""),
                "status": t.get("status", ""),
                "output": t.get("output", ""),
                "ms": t.get("ms", t.get("duration_ms", 0)),
                "reason": (t.get("extra") or {}).get("reason", ""),
                "prompt": t.get("prompt", ""),
                "direct": bool((t.get("extra") or {}).get("direct")),
                "broadcast_id": t.get("broadcast_id") or "",
                "error_kind": t.get("error_kind") or "",
                "layer": t.get("layer") or "",
                "tool_trace": list((t.get("extra") or {}).get("tool_trace") or []),
            })
        return items

    @staticmethod
    def _turn_view(t: dict, *, lane: str, fork_seq=None, prefix: str = "") -> dict:
        seq = t.get("seq")
        tid = t.get("id") or (f"{seq:04d}" if isinstance(seq, int) else "")
        if prefix and tid:
            tid = f"{prefix}-{tid}"
        elif prefix:
            tid = prefix
        return {
            "id": tid,
            "agent": t.get("agent", ""),
            "status": t.get("status", ""),
            "output": t.get("output", ""),
            "ms": t.get("ms", t.get("duration_ms", 0)),
            "reason": (t.get("extra") or {}).get("reason", ""),
            "prompt": t.get("prompt", ""),
            "lane": lane,
            "fork_seq": fork_seq,
            "kind": t.get("kind") or "turn",
            "direct": bool((t.get("extra") or {}).get("direct")),
            "broadcast_id": t.get("broadcast_id") or "",
            "error_kind": t.get("error_kind") or "",
            "layer": t.get("layer") or "",
            "usage": (t.get("usage") if isinstance(t.get("usage"), dict)
                      else ("unknown" if t.get("agent") in LANES else None)),
            # M1/M2 工具轨迹：由 turn.extra.tool_trace 投影而来；纯文本回合为空数组
            "tool_trace": list((t.get("extra") or {}).get("tool_trace") or []),
        }

    @staticmethod
    def load_merged_view(root: str, run_id: str) -> dict:
        """按段序列拼接：前缀 → fork → 左 → 右 → merge → 续写（不排序）。"""
        run_dir = os.path.join(root, "runs", run_id)
        meta = RunMeta.load(run_dir, run_id)
        if meta.kind != "discuss":
            return {"turns": RunStore.load_turns(root, run_id), "merged": False}
        store = RunStore(root, run_id=run_id)
        records = store.records()
        if not any(r.get("kind") == "fork" for r in records):
            return {"turns": RunStore.load_turns(root, run_id), "merged": False}
        out = []
        for r in records:
            kind = r.get("kind") or "turn"
            if kind == "fork":
                for lane, cid in zip(("doubao", "workbuddy"), r.get("fork_ref") or []):
                    if not cid:
                        continue
                    # 整段对话（含老板发进来的提问）都要按顺序进合并视图；
                    # 快照/互评仍走 _lane_turns，只取该 lane 的模型产出。
                    for t in RunStore.load_turns(root, cid):
                        t_lane = lane if t.get("agent") in ("doubao", "workbuddy") else "host"
                        view = RunStore._turn_view(
                            t, lane=t_lane, fork_seq=r.get("seq"),
                            prefix=f"{r.get('seq')}-{t_lane}")
                        # 合并视图按 side 把整段对话分回左右两列（host 回合靠它归属）
                        view["side"] = lane
                        out.append(view)
                continue
            if kind not in ("turn", "merge", "conclude"):
                continue
            lane = r.get("lane") or "host"
            output = r.get("output") or ""
            summary = {}
            if kind == "merge":
                try:
                    decision = store.read_merge(int(r.get("seq")))
                    summary = decision.get("summary") or {}
                    # 旧数据兼容：老 merge 记录里的 chosen 照旧展示，V2 不再写
                    if decision.get("chosen"):
                        output += f"（裁决：{decision['chosen']}）"
                except Exception:
                    pass
            item = RunStore._turn_view(r, lane=lane)
            item["output"] = output
            if kind == "merge":
                item["summary"] = summary
            out.append(item)
        return {"turns": out, "merged": True}


class _RunWriter:
    """单个 run 目录的常驻写线程。

    seq 计数器只在写线程内递增；调用方提交闭包后同步等 ack，不在锁里做 IO。
    同 run 的 turn / 补抓 / 结构记录严格 FIFO，不会出现补抓排在 merge 之后。
    """

    def __init__(self, root: str, run_id: str):
        # 启动扫一次目录定初值，此后只有本线程会再动 n
        self.store = RunStore(root, run_id=run_id)
        self._q = queue.Queue()
        self.thread = threading.Thread(
            target=self._loop, daemon=True, name=f"pb-writer-{run_id}")
        self.thread.start()

    def _loop(self):
        while True:
            fn, args, kwargs, ack = self._q.get()
            try:
                ack["result"] = fn(*args, **kwargs)
            except BaseException as exc:      # noqa: BLE001 - 原样传回调用方
                ack["error"] = exc
            finally:
                ack["event"].set()

    def submit(self, fn, *args, **kwargs):
        ack = {"event": threading.Event()}
        self._q.put((fn, args, kwargs, ack))
        ack["event"].wait()
        if "error" in ack:
            raise ack["error"]
        return ack.get("result")


def _writer_for(run_dir: str) -> _RunWriter:
    """按 run 目录取唯一写线程（进程内所有权，见 SPEC W5 写入模型）。"""
    key = os.path.abspath(run_dir)
    with _WRITERS_LOCK:
        w = _WRITERS.get(key)
        if w is None:
            root = os.path.dirname(os.path.dirname(key))
            w = _RunWriter(root, os.path.basename(key))
            _WRITERS[key] = w
        return w
