"""Patchbay 本地 Web UI（v1）。

启动：
    python pb_web.py
然后浏览器打开 http://127.0.0.1:8765
"""

import json
import os
import queue
import secrets
import shutil
import sys
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

from patchbay import relay, memory, auto as automode, config, sponsors  # noqa: E402
from patchbay.adapters.base import Turn  # noqa: E402
from patchbay.store import (  # noqa: E402
    RunMeta, RunStore, bind_sessions, fork_enabled, load_bind, verify_snapshot,
)

PORT = config.UI_PORT
WEB = str(config.WEB_DIR)
LOCK = threading.Lock()
WORKER = None   # 服务端只用一个 Worker，/api/sessions 也要借它的适配器

STATE = {
    "status": "未开始",
    "run_id": "",
    "bound": {},
    "models": {"doubao": "", "workbuddy": ""},
    "turns": [],
    "speaker": "doubao",
    "last_output": "",
    "busy": False,
    "busy_agent": None,
    "busy_since": None,
    "progress": None,
    "stopping": False,
    "pending": 0,
    "worker_cmd": "",
    "worker_since": None,
    "auto": False,
    "auto_rounds": 0,
    "auto_max": automode.AUTO_MAX,
    "auto_sign": 0,
    "auto_stop": None,
}

# 模型选项缓存：打开一次 harness 菜单要几秒，10 分钟内直接复用
MODEL_CACHE = {}
MODEL_TTL = 600

CMD = queue.Queue()
CANCEL = threading.Event()
STOP = threading.Event()

# ---------- 分叉/合并：按 run 登记状态（PB_FORK=1 才启用，旧路径不动） ----------
FORK = fork_enabled()
RUNS = {}            # run_id -> 该 run 的工作副本（活跃 run 由 STATE 同步）
RUN_EVENTS = {}      # run_id -> {"cancel": Event, "stop": Event}
PENDING = {}         # run_id -> 排队中的 next 指令数
PENDING_LANES = {}   # (run_id, lane) -> 排队中的定向指令数
RUN_FIELDS = (
    "status", "turns", "speaker", "last_output", "busy", "busy_agent",
    "busy_since", "progress", "stopping", "pending", "auto", "auto_rounds",
    "auto_max", "auto_sign", "auto_stop",
)


def _new_run_record(run_id: str, kind: str = "discuss", state: str = "running") -> dict:
    return {
        "run_id": run_id,
        "kind": kind,
        "state": state,
        "status": "未开始",
        "turns": [],
        "speaker": "doubao",
        "last_output": "",
        "busy": False,
        "busy_agent": None,
        "busy_since": None,
        "progress": None,
        "stopping": False,
        "pending": 0,
        "auto": False,
        "auto_rounds": 0,
        "auto_max": automode.AUTO_MAX,
        "auto_sign": 0,
        "auto_stop": None,
        "lanes": {name: {"busy": False, "pending": 0}
                  for name in ("doubao", "workbuddy")},
    }


def _ensure_run(run_id: str, store=None) -> dict | None:
    if not FORK or not run_id:
        return None
    with LOCK:
        rec = RUNS.get(run_id)
        if rec is None:
            kind, state = "discuss", "running"
            meta = getattr(store, "meta", None) if store is not None else None
            if meta is not None:
                kind, state = meta.kind, meta.state
            rec = _new_run_record(run_id, kind, state)
            RUNS[run_id] = rec
        return rec


def _run_events(run_id: str) -> dict:
    with LOCK:
        box = RUN_EVENTS.get(run_id)
        if box is None:
            box = {"cancel": threading.Event(), "stop": threading.Event()}
            RUN_EVENTS[run_id] = box
        return box


def _sync_active():
    """把当前 STATE（活跃 run 的工作副本）同步进 RUNS[run_id]。"""
    if not FORK:
        return
    with LOCK:
        rid = STATE.get("run_id") or ""
        if not rid:
            return
        rec = RUNS.get(rid)
        if rec is None:
            rec = _new_run_record(rid)
            RUNS[rid] = rec
        for key in RUN_FIELDS:
            rec[key] = STATE[key]
        agent = rec.get("busy_agent")
        rec["pending"] = int(PENDING.get(rid, 0))
        for name, lane in rec["lanes"].items():
            lane["busy"] = bool(rec["busy"] and agent == name)
            lane["pending"] = int(PENDING_LANES.get((rid, name), 0))


def _pending_lane(interject) -> str:
    try:
        target, _ = relay.parse_mention(interject or "")
    except Exception:
        target = None
    return target if target in ("doubao", "workbuddy") else ""


def _pending_inc(payload: dict):
    if not FORK:
        return
    rid = (payload or {}).get("run_id") or ""
    if not rid:
        return
    lane = _pending_lane((payload or {}).get("interject"))
    with LOCK:
        PENDING[rid] = PENDING.get(rid, 0) + 1
        if lane:
            PENDING_LANES[(rid, lane)] = PENDING_LANES.get((rid, lane), 0) + 1


def _pending_dec(payload: dict):
    if not FORK:
        return
    rid = (payload or {}).get("run_id") or ""
    if not rid:
        return
    lane = _pending_lane((payload or {}).get("interject"))
    with LOCK:
        PENDING[rid] = max(0, PENDING.get(rid, 1) - 1)
        if lane:
            key = (rid, lane)
            PENDING_LANES[key] = max(0, PENDING_LANES.get(key, 0) - 1)


def _queue_next(payload: dict):
    _pending_inc(payload)
    CMD.put(("next", payload))


def _drop_routed(items):
    for kind, payload in items:
        if kind == "next":
            _pending_dec(payload)


def _drain_queue(run_id: str | None = None):
    """缺省清空全部；带 run_id 时只丢这个 run 的指令，不动别的 run。"""
    # Dispatcher 线程可能已经把指令从 CMD 搬进私有队列，前后各清一次夹住中间态
    _drop_routed(DISPATCH.clear(run_id))
    keep = []
    while True:
        try:
            kind, payload = CMD.get_nowait()
        except queue.Empty:
            break
        pr = payload.get("run_id") if isinstance(payload, dict) else ""
        drop = run_id is None or pr == run_id
        if drop:
            if kind == "next":
                _pending_dec(payload)
            continue
        keep.append((kind, payload))
    for kind, payload in keep:
        CMD.put((kind, payload))
    _drop_routed(DISPATCH.clear(run_id))


def _reset_pending():
    with LOCK:
        PENDING.clear()
        PENDING_LANES.clear()


class Dispatcher:
    """CMD 仍是一条入口队列；这里按 payload.run_id 投进各 run 的私有队列。

    V1 只有一台执行 Worker（Playwright sync API 不能同进程多线程驱动），
    私有队列保证指令归属与顺序不串，执行仍由 Worker 串行取用。
    """

    def __init__(self):
        self._cond = threading.Condition()
        self._queues = {}
        self._order = []
        self._cursor = 0

    def push(self, run_id: str, kind, payload):
        with self._cond:
            if run_id not in self._queues:
                self._queues[run_id] = []
                self._order.append(run_id)
            self._queues[run_id].append((kind, payload))
            self._cond.notify()

    def take(self):
        with self._cond:
            while True:
                for i in range(len(self._order)):
                    rid = self._order[(self._cursor + i) % len(self._order)]
                    q = self._queues.get(rid) or []
                    if q:
                        item = q.pop(0)
                        self._cursor = (self._order.index(rid) + 1) % len(self._order)
                        return rid, item[0], item[1]
                self._cond.wait()

    def clear(self, run_id: str | None = None) -> list:
        """取走并返回被丢弃的指令；run_id=None 清全部。"""
        with self._cond:
            if run_id is None:
                dropped = []
                for q in self._queues.values():
                    dropped.extend(q)
                self._queues.clear()
                self._order.clear()
                self._cursor = 0
                return dropped
            dropped = self._queues.pop(run_id, [])
            if run_id in self._order:
                self._order.remove(run_id)
                self._cursor = 0
            return dropped

    def qsize(self) -> int:
        with self._cond:
            return sum(len(q) for q in self._queues.values())


DISPATCH = Dispatcher()


def _dispatch_loop():
    """单入口 CMD → 按 run_id 分拣到私有队列。仅 PB_FORK=1 时启动。"""
    while True:
        kind, payload = CMD.get()
        rid = payload.get("run_id") if isinstance(payload, dict) else ""
        DISPATCH.push(rid or "", kind, payload)


def _public_runs() -> list:
    """§6.1 的 runs[]：每项只带 run_id/kind/state/lanes/busy。"""
    if not FORK:
        return []
    with LOCK:
        snaps = [(rid, rec["kind"], rec["state"], bool(rec["busy"]),
                  {name: (bool(lane.get("busy")), int(lane.get("pending", 0)))
                   for name, lane in rec["lanes"].items()})
                 for rid, rec in RUNS.items()]
    rows = []
    for rid, kind, state, busy, lane_state in snaps:
        bind = load_bind(os.path.join(ROOT, "runs", rid))
        info = {x["lane"]: x for x in bind["lanes"]}
        names = [x["lane"] for x in bind["lanes"]] or list(lane_state)
        rows.append({
            "run_id": rid,
            "kind": kind,
            "state": state,
            "busy": busy,
            "lanes": [{
                "lane": name,
                "busy": lane_state.get(name, (False, 0))[0],
                "pending": lane_state.get(name, (False, 0))[1],
                "session_id": (info.get(name) or {}).get("session_id", ""),
                "title": (info.get(name) or {}).get("title", ""),
            } for name in names],
        })
    return rows


BLOCKING_KINDS = ("事实错误", "与主线前提矛盾", "违反老板约束", "不可执行")


def _latest_fork(records: list) -> dict | None:
    forks = [r for r in records if r.get("kind") == "fork"]
    return forks[-1] if forks else None


def _fork_children(parent_id: str):
    store = RunStore(ROOT, run_id=parent_id)
    fork = _latest_fork(store.records())
    if not fork:
        return None, {}
    children = {}
    for lane, cid in zip(("doubao", "workbuddy"), fork.get("fork_ref") or []):
        if cid:
            children[lane] = cid
    return fork, children


def _run_busy(run_id: str) -> bool:
    rec = RUNS.get(run_id)
    if rec is not None:
        return bool(rec.get("busy") or any(
            lane.get("busy") for lane in rec.get("lanes", {}).values()))
    return False


def _merge_block_reason(parent_id: str) -> str:
    """合并前置：主线 frozen、两侧 state=idle 且补抓完成（SPEC W8）。"""
    if not FORK:
        return "PB_FORK 未开启"
    if not parent_id:
        return "缺 parent_id"
    store = RunStore(ROOT, run_id=parent_id)
    meta = RunMeta.load(store.dir, parent_id)
    if meta.kind != "discuss":
        return "direct run 不可合并"
    if meta.state != "frozen":
        return f"主线不是 frozen（当前 {meta.state}）"
    fork, children = _fork_children(parent_id)
    if not fork or len(children) != 2:
        return "找不到这一轮分叉的两侧 run"
    if store.patch_pending:
        return "主线还有补抓在途"
    for lane, cid in children.items():
        cstore = RunStore(ROOT, run_id=cid)
        cmeta = RunMeta.load(cstore.dir, cid)
        if cmeta.parent_id != parent_id or cmeta.fork_seq != fork.get("seq"):
            return f"{lane} 子 run 血统不符"
        if cmeta.state != "running":
            return f"{lane} 子 run 状态 {cmeta.state}"
        if _run_busy(cid):
            return f"{lane} 还在生成"
        if cstore.patch_pending:
            return f"{lane} 还有补抓在途"
    for r in store.records():
        if r.get("kind") == "merge" and r.get("fork_ref") == fork.get("fork_ref"):
            return "这一轮分叉已经合并过"
    return ""


def _cancel_block_reason(parent_id: str) -> str:
    if not FORK:
        return "PB_FORK 未开启"
    store = RunStore(ROOT, run_id=parent_id)
    meta = RunMeta.load(store.dir, parent_id)
    if meta.kind != "discuss" or meta.state != "frozen":
        return "主线不在可分叉状态"
    _, children = _fork_children(parent_id)
    if len(children) != 2:
        return "找不到两侧 run"
    for lane, cid in children.items():
        cstore = RunStore(ROOT, run_id=cid)
        cmeta = RunMeta.load(cstore.dir, cid)
        if cmeta.state != "running":
            return f"{lane} 子 run 状态 {cmeta.state}"
        if _run_busy(cid) or cstore.patch_pending or cstore._lane_turns(lane):
            return f"{lane} 已产生结果，不能取消"
    return ""

# 组长（Codex 等外部接入方）凭据：本机文件，删掉即撤销，重启后重新生成。
LEADER_LABEL = config.LEADER_LABEL
LEADER_TOKEN_FILE = str(config.LEADER_TOKEN_FILE)

# 老板专属操作：组长可以主持（绑定/续会/点名/读记录），但不能替老板拍板或改环境。
LEADER_BLOCKED = {
    "/api/new", "/api/stop", "/api/auto", "/api/retro",
    "/api/memory", "/api/model", "/api/doubao_mode", "/api/approve",
}


def ensure_leader_token():
    """准备组长凭据：优先环境变量，其次 .runtime/leader_token（没有就生成一个）。"""
    tok = (os.environ.get("PB_LEADER_TOKEN") or "").strip()
    if tok:
        return tok
    try:
        with open(LEADER_TOKEN_FILE, encoding="utf-8") as f:
            tok = f.read().strip()
        if tok:
            return tok
    except Exception:
        pass
    try:
        os.makedirs(os.path.dirname(LEADER_TOKEN_FILE), exist_ok=True)
        tok = secrets.token_urlsafe(32)
        with open(LEADER_TOKEN_FILE, "w", encoding="utf-8") as f:
            f.write(tok + "\n")
        return tok
    except Exception:
        return ""


def current_leader_token():
    """每次现读文件：删掉凭据文件即刻失效。"""
    tok = (os.environ.get("PB_LEADER_TOKEN") or "").strip()
    if tok:
        return tok
    try:
        with open(LEADER_TOKEN_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def role_from_auth(header):
    """没带 Authorization = 本机 UI（老板）；组长凭据 = leader；其他 = None（拒绝）。"""
    raw = (header or "").strip()
    if not raw:
        return "boss"
    if raw.lower().startswith("bearer "):
        tok = raw[7:].strip()
        expected = current_leader_token()
        if tok and expected and secrets.compare_digest(tok, expected):
            return "leader"
    return None


def role_say(role):
    return (LEADER_LABEL if role == "leader" else "老板") + "说："


def role_agent(role):
    return "leader" if role == "leader" else "host"


def auto_beep():
    """自动任务收尾提示音：两声短音，播放失败不影响主流程。"""
    try:
        import winsound
    except Exception:
        return

    def play():
        try:
            winsound.Beep(880, 140)
            winsound.Beep(1320, 220)
        except Exception:
            try:
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
            except Exception:
                pass

    threading.Thread(target=play, daemon=True).start()


class Worker(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.adapters = {}
        self.store = None
        self._desk_up = False
        self._desk_next_try = 0.0  # 桌面端拉起失败后的下次重试时间
        self._desk_note = ""

    def _ad(self, name):
        if name == "doubao":
            from patchbay import _desk
            now = time.time()
            # 每轮都验端口：桌面端随时可能退出，不能靠 10 秒缓存蒙混过去
            up = _desk.port_alive(timeout=0.8)
            if not up and now >= self._desk_next_try:
                self._desk_next_try = now + 30
                with LOCK:
                    STATE["doubao_channel"] = "桌面端启动中…"
                    if STATE["busy"]:
                        STATE["status"] = "豆包桌面端启动中…"
                try:
                    ok, why = _desk.ensure(wait=60)
                except Exception as exc:
                    ok, why = False, str(exc)
                self._desk_note = "" if ok else why
                up = _desk.port_alive(timeout=0.8)
                with LOCK:
                    if STATE["busy"]:
                        STATE["status"] = "doubao 正在生成…"
            self._desk_up = up
            cur = self.adapters.get(name)
            if cur is not None and not str(getattr(cur, "cdp", "")).endswith(f":{config.DOUBAO_CDP_PORT}"):
                # 旧版本可能缓存过网页版适配器，统一换回桌面版
                self.adapters.pop(name, None)
                relay._CACHE.pop(name, None)
                with LOCK:
                    MODEL_CACHE.pop(name, None)
        if name not in self.adapters:
            self.adapters[name] = relay.get_adapter(name)
        if name == "doubao":
            with LOCK:
                if self._desk_up:
                    STATE["doubao_channel"] = f"桌面版 {config.DOUBAO_CDP_PORT}"
                elif self._desk_note:
                    STATE["doubao_channel"] = "桌面端未就绪：" + self._desk_note[:80]
                else:
                    STATE["doubao_channel"] = "桌面端未就绪"
        return self.adapters[name]

    @staticmethod
    def set_status(text):
        with LOCK:
            STATE["status"] = text

    def run(self):
        while True:
            if FORK:
                _, kind, payload = DISPATCH.take()
            else:
                kind, payload = CMD.get()
            # 每接一条新指令就解除"停止"状态，否则停止过后一条指令会被吞掉
            CANCEL.clear()
            if kind == "next":
                _pending_dec(payload)
                if FORK and isinstance(payload, dict):
                    rid = payload.get("run_id") or ""
                    if rid:
                        _run_events(rid)["cancel"].clear()
            if FORK and isinstance(payload, dict):
                pr = payload.get("run_id") or ""
                with LOCK:
                    active = STATE.get("run_id") or ""
                if pr and active and pr != active:
                    # 本阶段只有一台执行 Worker：非活跃 run 的指令不落到别人家的 store
                    self.set_status(f"run {pr} 暂不可执行（当前 {active}）")
                    continue
            if kind == "next" and payload.get("auto"):
                with LOCK:
                    auto_on = bool(STATE["auto"])
                if not auto_on:
                    continue        # 自动已关，丢掉排队的自动接力
            with LOCK:
                STATE["worker_cmd"] = kind
                STATE["worker_since"] = time.time()
            try:
                if kind == "bind":
                    self.on_bind(payload)
                elif kind == "start":
                    self.on_start(payload.get("topic", ""), payload.get("bind"),
                                  payload.get("role") or "boss")
                elif kind == "next":
                    self.on_next(payload.get("interject", ""), payload.get("bind") or {},
                                 payload.get("role") or "boss")
                elif kind == "host":
                    self.on_host(payload.get("text", ""), payload.get("agent") or "host")
                elif kind == "new":
                    self.on_new()
                elif kind == "open":
                    self.on_open(payload)
                elif kind == "retro":
                    self.on_retro()
                elif kind == "sessions":
                    self.on_sessions(payload)
                elif kind == "models":
                    self.on_models(payload)
                elif kind == "model":
                    self.on_model(payload)
                elif kind == "doubao_mode":
                    self.on_doubao_mode(payload)
                elif kind == "recover":
                    self.on_recover(payload)
                elif kind == "fork":
                    self.on_fork(payload)
                elif kind == "merge":
                    self.on_merge(payload)
                elif kind == "dispute":
                    self.on_dispute(payload)
                elif kind == "fork_cancel":
                    self.on_fork_cancel(payload)
                elif kind == "conclude":
                    self.on_conclude(payload)
                elif kind == "noop":
                    self.set_status("已停止")
            except Exception as e:
                self.set_status(f"错误：{e}")
            finally:
                with LOCK:
                    STATE["worker_cmd"] = ""
                    STATE["worker_since"] = None

    def on_bind(self, name):
        self.set_status(f"绑定 {name} …")
        if name == "doubao":
            from patchbay import _desk
            ok, why = _desk.ensure()
            if not ok:
                with LOCK:
                    STATE["bound"][name] = {"ok": False, "why": why}
                    STATE["status"] = f"{name}：失败 {why}"
                return
            self.adapters.pop("doubao", None)   # 换了通道就重建适配器
            relay._CACHE.pop("doubao", None)
        ok, why = self._ad(name).ready()
        with LOCK:
            STATE["bound"][name] = {"ok": ok, "why": why}
            STATE["status"] = f"{name}：{'已绑定' if ok else '失败 ' + why}"

    def _host_turn(self, text: str, agent: str = "host"):
        """主持人的话也作为一轮记进页面和流水：老板记 host，组长记 leader。"""
        turn = Turn(
            id="", agent=agent, prompt="", output=text, status="ok",
            started_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            ended_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            duration_ms=0, raw_ref="", extra={},
        )
        if self.store:
            self.store.save(turn)
        with LOCK:
            STATE["turns"].append({
                "id": turn.id, "agent": agent, "status": "ok",
                "output": text, "ms": 0, "reason": "", "prompt": "",
            })
        return turn

    def on_host(self, text, agent="host"):
        """HTTP 侧要往会议记录里补一条主持发言（如老板批准开工）时走这里。"""
        text = (text or "").strip()
        if text:
            self._host_turn(text, agent=agent)

    def on_start(self, topic, bind=None, role="boss"):
        _sync_active()
        self.store = RunStore(ROOT)
        # 记下这段话题绑的是两边哪个会话，重启后靠它把历史和 harness 对上
        self.store.bind({
            "topic": topic,
            "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "ts": int(time.time()),
            "bind": bind or {},
        })
        with LOCK:
            STATE["run_id"] = self.store.run_id
            STATE["turns"] = []
            STATE["speaker"] = "workbuddy"
            STATE["last_output"] = ""
            STATE["busy"] = False
            STATE["busy_agent"] = None
            STATE["busy_since"] = None
            STATE["progress"] = None
            STATE["stopping"] = False
            STATE["auto_rounds"] = 0
            STATE["auto_sign"] = 0
            STATE["auto_stop"] = None
            STATE["status"] = f"开始，run={self.store.run_id}"
        _ensure_run(self.store.run_id, self.store)
        _sync_active()
        STOP.clear()
        # 话题先给小陈；之后两人轮流接对方的原话。
        leader = role == "leader"
        self._host_turn(("话题：" if not leader else role_say(role)) + topic,
                        agent=role_agent(role))
        self._ask("workbuddy", (role_say(role) + topic) if leader else topic)

    def on_doubao_mode(self, mode):
        self.set_status(f"豆包切到 {mode} 模式…")
        try:
            from patchbay import _edge
            ok = _edge.restart(mode)
            with LOCK:
                MODEL_CACHE.pop("doubao", None)
            ad = self._ad("doubao")
            ad._page = None      # 换了个浏览器，旧页面句柄作废
            ok2, why = ad.ready()
            with LOCK:
                STATE["bound"]["doubao"] = {"ok": ok2, "why": why}
                STATE["status"] = (f"豆包 {mode} 模式就绪" if (ok and ok2)
                                   else f"豆包 {mode} 模式失败：{why if ok else '端口没起来'}")
        except Exception as e:
            with LOCK:
                STATE["status"] = f"切换模式失败：{e}"

    def on_sessions(self, payload):
        target, ev, box = payload
        try:
            ad = self._ad(target)
            box["items"] = ad.sessions()
            box["current"] = ad.current_session()
            try:
                model = ad.current_model()
            except Exception:
                model = ""
            with LOCK:
                STATE["bound"][target] = {"ok": True, "why": "会话列表正常"}
                if model:
                    STATE["models"][target] = model
        except Exception as e:
            box["error"] = str(e)
            with LOCK:
                STATE["bound"][target] = {"ok": False, "why": str(e)[:120]}
        finally:
            ev.set()

    def on_models(self, payload):
        target, ev, box = payload
        try:
            ad = self._ad(target)
            box["current"] = ad.current_model()
            box["items"] = ad.models()
            with LOCK:
                STATE["models"][target] = box["current"]
                MODEL_CACHE[target] = {"items": box["items"], "at": time.time()}
        except Exception as e:
            box["error"] = str(e)
        finally:
            ev.set()

    def on_model(self, payload):
        target, name, ev, box = payload
        try:
            ad = self._ad(target)
            box["current"] = ad.set_model(name)
            with LOCK:
                STATE["models"][target] = box["current"]
                STATE["status"] = f"{target} 模型：{box['current']}"
        except Exception as e:
            box["error"] = str(e)
            with LOCK:
                STATE["status"] = f"切换模型失败：{e}"
        finally:
            ev.set()

    def on_open(self, payload):
        target, sid = payload["target"], payload["id"]
        self.set_status(f"切换 {target} 会话…")
        try:
            self._ad(target).open_session(sid)
            with LOCK:
                STATE["status"] = f"{target} 已切到会话 {sid}"
        except Exception as e:
            with LOCK:
                STATE["status"] = f"切换失败：{e}"

    def on_next(self, interject, bind=None, role="boss"):
        raw_all = (interject or "").strip()
        target, direct_text = relay.parse_mention(raw_all)
        leader = role == "leader"
        say = role_say(role)
        host_agent = role_agent(role)

        # 没有正在进行的 run：第一条消息直接开新会话，不再要求先点「开始」
        if not self.store:
            text = direct_text.strip() if target else raw_all
            if not text:
                self.set_status("输入一句话开始新对话")
                return
            if FORK and target:
                self._ask_direct(target, (say + text) if leader else text)
                return
            _sync_active()
            self.store = RunStore(ROOT)
            self.store.bind({
                "topic": text,
                "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "ts": int(time.time()),
                "bind": bind or {},
            })
            with LOCK:
                STATE["run_id"] = self.store.run_id
                STATE["turns"] = []
                STATE["speaker"] = "workbuddy"
                STATE["last_output"] = ""
                STATE["busy"] = False
                STATE["busy_agent"] = None
                STATE["busy_since"] = None
                STATE["progress"] = None
                STATE["stopping"] = False
                STATE["auto_rounds"] = 0
                STATE["auto_sign"] = 0
                STATE["auto_stop"] = None
                STATE["status"] = f"开始，run={self.store.run_id}"
            _ensure_run(self.store.run_id, self.store)
            _sync_active()
            STOP.clear()
            if target:
                self._host_turn(say + raw_all, agent=host_agent)
                self._ask(target, (say + text) if leader else text, direct=True)
            else:
                self._host_turn(("话题：" if not leader else say) + text,
                                agent=host_agent)
                self._ask("workbuddy", (say + text) if leader else text)
            return

        # @某人 = 单聊：跳过模板包装，只发给他，另一个模型不动
        if target:
            text = direct_text.strip()
            if not text:
                self.set_status(f"@{target} 后面没有内容")
                return
            if FORK:
                self._ask_direct(target, (say + text) if leader else text)
                return
            self._host_turn(say + raw_all, agent=host_agent)
            self._ask(target, (say + text) if leader else text, direct=True)
            return
        if FORK and self.store is not None:
            meta = RunMeta.load(self.store.dir, self.store.run_id)
            if meta.state in ("frozen", "disputed", "merged"):
                self.set_status(f"主线 {meta.state}，先合并/裁决再继续")
                return
        with LOCK:
            who = STATE["speaker"]
            last = STATE["last_output"]
            raw = raw_all
            if raw:
                # 老板/组长插话 = 新指令，轮数从这一轮重新算
                STATE["auto_rounds"] = 0
                STATE["auto_sign"] = 0
                STATE["auto_stop"] = None
        # 纯接力：对方原话直接发过去，只有插话时才附一句署名。
        text = last.strip()
        if raw:
            text = (text + "\n\n" if text else "") + say + raw
        if raw:
            self._host_turn(say + raw, agent=host_agent)
        if not text.strip():
            self.set_status("没有可发送的内容")
            return
        self._ask(who, text)

    def _ask_direct(self, target, text):
        """私聊独立成 run（W6）：自己的目录/流水/bind，主线 turns 不沾。"""
        parent = self.store
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        topic = (text or "").strip()[:120]
        run = RunStore(ROOT)
        if run.meta is not None:
            run.meta.kind = "direct"
            run.meta.parent_id = parent.run_id if parent is not None else None
            # 私聊不是分叉点，0 表示非 fork 派生，避免与真实 fork_seq 相撞
            run.meta.fork_seq = 0
            run.meta.origin_lane = target
            run.meta.topic = topic
            run.meta.updated_at = now
            run.meta.save(run.dir)
        sid = self._bound_sid(parent, target) if parent is not None else ""
        title = ""
        if parent is not None:
            for item in load_bind(parent.dir)["lanes"]:
                if item["lane"] == target:
                    title = item.get("title") or ""
        run.bind({
            "topic": topic, "at": now, "ts": int(time.time()),
            "lanes": [{"lane": target, "session_id": sid, "title": title}],
            "broadcast_shared": [],
        })
        _ensure_run(run.run_id, run)
        self.set_status(f"私聊 {target} · run={run.run_id}")
        self._ask(target, text, direct=True, store=run)

    def on_new(self):
        """新对话：研讨会上一场有内容时先在后台安静复盘，再清空实时会话。"""
        _sync_active()
        old = self.store
        with LOCK:
            turns = len(STATE["turns"])
        # 复盘期间 run_id 还是旧的，前端用「新对话」占位屏蔽旧 run 的重新渲染
        if old is not None and turns >= 2:
            self.set_status("正在复盘上一场…")
            self.on_retro(store=old, quiet=True)
        self.store = None
        with LOCK:
            STATE["run_id"] = ""
            STATE["turns"] = []
            STATE["speaker"] = "doubao"
            STATE["last_output"] = ""
            STATE["busy"] = False
            STATE["busy_agent"] = None
            STATE["busy_since"] = None
            STATE["progress"] = None
            STATE["stopping"] = False
            STATE["auto_rounds"] = 0
            STATE["auto_sign"] = 0
            STATE["auto_stop"] = None
            STATE["status"] = "新对话，输入第一条消息开始"
        STOP.clear()

    @staticmethod
    def _bound_sid(store, name):
        try:
            bind = bind_sessions(load_bind(store.dir))
            return str((bind.get(name) or {}).get("id") or "").strip()
        except Exception:
            return ""

    def _set_progress(self, name, token, p):
        with LOCK:
            if STATE.get("busy_agent") != name:
                return
            if STATE.get("stopping"):
                return
            cur = STATE.get("progress") or {}
            if cur.get("token") and cur["token"] != token:
                return
            q = dict(p or {})
            q["agent"] = name
            q["token"] = token
            q["updated_at"] = time.time()
            q["steps"] = (q.get("steps") or [])[:5]
            if "started_at" not in q and cur.get("started_at"):
                q["started_at"] = cur["started_at"]
            STATE["progress"] = q

    def _ask(self, name, text, direct=False, quiet=False, store=None, timeout=0,
             persist=True):
        # WorkBuddy / 豆包都可能跑长任务（抓日志、改代码）；统一给 15 分钟，
        # 中途可用「停止」中断，不能因为 4 分钟没答完就把已经生成的回答丢掉。
        timeout = timeout or 900
        run_store = store or self.store
        independent = run_store is not None and run_store is not self.store
        if FORK and run_store is not None:
            ev = _run_events(run_store.run_id)
        else:
            ev = {"cancel": CANCEL, "stop": STOP}
        if ev["cancel"].is_set():
            self.set_status("已停止")
            ev["stop"].clear()
            return
        ev["stop"].clear()
        token = uuid.uuid4().hex
        started = time.time()
        with LOCK:
            auto_on = bool(STATE["auto"])
            STATE["busy"] = True
            STATE["busy_agent"] = name
            STATE["busy_since"] = started
            STATE["stopping"] = False
            STATE["progress"] = {
                "agent": name,
                "token": token,
                "started_at": started,
                "phase": "waiting",
                "label": "准备中",
                "step": "",
                "steps": [],
                "source": "fallback",
                "updated_at": started,
            }
        self.set_status(f"{name} 正在生成…")
        if independent:
            with LOCK:
                rec = RUNS.get(run_store.run_id)
                if rec is None:
                    rec = _new_run_record(run_store.run_id, "direct", "running")
                    RUNS[run_store.run_id] = rec
                rec.update({"busy": True, "busy_agent": name, "busy_since": started,
                            "status": f"{name} 正在生成…"})
        _sync_active()
        t0 = started
        handoff = None
        try:
            ad = self._ad(name)
            # 两边都必须回到绑定的会话再发；切不过去就报错，不能发到当前碰巧打开的会话
            if run_store is not None:
                sid = self._bound_sid(run_store, name)
                if sid:
                    try:
                        cur = str(ad.current_session() or "").strip()
                    except Exception:
                        cur = ""
                    if cur != sid:
                        try:
                            ad.open_session(sid)
                        except Exception as exc:
                            raise RuntimeError(f"session_switch_failed: {exc}")
                        try:
                            cur2 = str(ad.current_session() or "").strip()
                        except Exception:
                            cur2 = ""
                        if cur2 != sid:
                            raise RuntimeError(
                                f"session_switch_failed: 当前 {cur2 or '未知'} != 绑定 {sid}"
                            )

            def on_progress(p):
                self._set_progress(name, token, p)

            send_text = text
            if not quiet:
                # 记录里只留用户/对方的原话，约束只发给 harness
                send_text = text.rstrip() + "\n\n" + relay.role_guard(name)
                if auto_on:
                    send_text += "\n\n" + relay.auto_guard()
            turn = ad.ask(send_text, timeout=timeout, on_progress=on_progress,
                          should_stop=ev["stop"].is_set)
            if not quiet:
                turn.prompt = text
                if auto_on:
                    handoff = automode.parse_marker(turn.output)
                    if handoff:
                        turn.extra["handoff"] = {"kind": handoff[0], "detail": handoff[1]}
                        turn.output = automode.strip_marker(turn.output)
                        turn.extra["len"] = len(turn.output)
        except Exception as exc:
            turn = Turn(
                id="", agent=name, prompt=text, output="", status="error",
                started_at=time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t0)),
                ended_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
                duration_ms=int((time.time() - t0) * 1000),
                raw_ref="", extra={"reason": str(exc) or "adapter_error"},
            )
        finally:
            with LOCK:
                STATE["busy"] = False
                STATE["busy_agent"] = None
                STATE["busy_since"] = None
                STATE["progress"] = None
                STATE["stopping"] = False
                if independent:
                    rec = RUNS.get(run_store.run_id)
                    if rec is not None:
                        rec.update({"busy": False, "busy_agent": None,
                                    "busy_since": None, "progress": None,
                                    "stopping": False})
        _sync_active()
        if not persist:
            # 互评这类内部问句不落盘，避免污染 lane 的段序列
            return turn
        if direct:
            turn.extra["direct"] = True
            turn.extra["mention"] = name
        target = run_store
        target.save(turn)
        if quiet:
            # 复盘跑在上一场的 store 上，不污染新对话的轮次与说话人
            with LOCK:
                if turn.status == "ok":
                    STATE["bound"][name] = {"ok": True, "why": "最近一轮正常"}
            with open(os.path.join(target.dir, "raw", f"{turn.id}.txt"), "w", encoding="utf-8") as f:
                f.write(turn.output or "")
            return turn
        if independent:
            # 私聊独立 run：只进自己的 turns/流水，主线轮次与 last_output 不动
            with LOCK:
                rec = RUNS.get(target.run_id)
                if rec is None:
                    rec = _new_run_record(target.run_id, "direct", "running")
                    RUNS[target.run_id] = rec
                rec["turns"].append({
                    "id": turn.id, "agent": name, "status": turn.status,
                    "output": turn.output, "ms": turn.duration_ms,
                    "reason": turn.extra.get("reason", ""),
                    "prompt": text[:600],
                })
                if turn.status == "ok":
                    rec["last_output"] = turn.output
                    rec["status"] = f"@{name} 私聊完成"
                    STATE["bound"][name] = {"ok": True, "why": "最近一轮正常"}
                elif turn.status == "interrupted":
                    rec["status"] = f"@{name} 已停止"
                else:
                    rec["status"] = f"@{name} {turn.status}：{turn.extra.get('reason','')}"
            with open(os.path.join(target.dir, "raw", f"{turn.id}.txt"), "w", encoding="utf-8") as f:
                f.write(turn.output or "")
            return turn
        with LOCK:
            STATE["turns"].append({
                "id": turn.id, "agent": name, "status": turn.status,
                "output": turn.output, "ms": turn.duration_ms,
                "reason": turn.extra.get("reason", ""),
                "prompt": text[:600],
            })
            # 指示灯只表示连接可用性：成功一轮能证明连接正常；
            # 超时/生成失败不代表断联，不要把指示器染红。
            if turn.status == "ok":
                STATE["bound"][name] = {"ok": True, "why": "最近一轮正常"}
            if turn.status == "ok":
                STATE["last_output"] = turn.output
                STATE["speaker"] = relay.other(name)
                STATE["status"] = f"第 {len(STATE['turns'])} 轮完成，轮到 {STATE['speaker']}"
            elif turn.status == "interrupted":
                STATE["status"] = f"{name} 已停止"
            else:
                STATE["status"] = f"{name} {turn.status}：{turn.extra.get('reason','')}"
        _sync_active()
        with open(os.path.join(target.dir, "raw", f"{turn.id}.txt"), "w", encoding="utf-8") as f:
            f.write(turn.output or "")
        with LOCK:
            auto_now = bool(STATE["auto"])
        if auto_now and not quiet and not direct:
            self._auto_after(turn, handoff)
        return turn

    def _auto_stop(self, reason, detail=""):
        with LOCK:
            STATE["auto"] = False
            STATE["auto_stop"] = {
                "reason": reason,
                "detail": (detail or "").strip()[:120],
                "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            tip = f"自动模式已停：{reason}"
            if STATE["auto_stop"]["detail"]:
                tip += f"（{STATE['auto_stop']['detail']}）"
            STATE["status"] = tip
        auto_beep()

    def _auto_after(self, turn, handoff):
        """自动模式：本轮成功后决定继续接力还是停。"""
        with LOCK:
            if not STATE["auto"]:
                return
            if turn.status != "ok":
                reason = f"回合 {turn.status}"
                detail = str(turn.extra.get("reason") or "")
                rounds = STATE["auto_rounds"]
                max_rounds = STATE["auto_max"]
            else:
                rounds = int(STATE["auto_rounds"]) + 1
                STATE["auto_rounds"] = rounds
                max_rounds = int(STATE["auto_max"] or automode.AUTO_MAX)
        if turn.status != "ok":
            self._auto_stop(reason, detail)
            return

        decision = handoff or automode.fallback_stop(turn.output)
        if decision:
            kind, detail = decision
            if kind == "boss":
                self._auto_stop("等老板", detail)
                return
            if kind == "agree":
                with LOCK:
                    if not STATE["auto"]:
                        return
                    STATE["auto_sign"] = int(STATE["auto_sign"] or 0) + 1
                    sign = STATE["auto_sign"]
                if sign >= 2:
                    self._auto_stop("双方一致", detail)
                    return
            else:
                with LOCK:
                    STATE["auto_sign"] = 0
        else:
            with LOCK:
                STATE["auto_sign"] = 0

        if rounds >= max_rounds:
            self._auto_stop(f"达到 {max_rounds} 轮上限")
            return

        with LOCK:
            if not STATE["auto"]:
                return
            rid = STATE.get("run_id") or ""
        _queue_next({"interject": "", "bind": {}, "auto": True, "run_id": rid})

    def on_recover(self, payload):
        """补抓：回合因“没抓到文本”超时后，从页面把已有的回答取回来写回记录。"""
        rid, tid = payload.get("run_id", ""), payload.get("tid", "")
        with LOCK:
            if STATE["run_id"] != rid:
                return
        store = RunStore(ROOT, run_id=rid)
        path = store.turn_path(tid)
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            return
        name = raw.get("agent", "")
        if name != "doubao":
            return
        if raw.get("status") != "timeout" or (raw.get("output") or "").strip():
            return
        try:
            ad = self._ad(name)
            fetch = getattr(ad, "fetch", None)
            if not callable(fetch):
                return
            sid = self._bound_sid(store, name)
            if sid:
                cur = str(ad.current_session() or "")
                if cur != sid:
                    # 页面已经切走，不能为了补旧回合把当前会话拽回去
                    RECOVER[f"{rid}/{tid}"] = {
                        "tries": RECOVER_MAX, "first": time.time(), "gave_up": True,
                    }
                    with LOCK:
                        if STATE["run_id"] == rid:
                            STATE["status"] = f"{tid} 所在会话已切走，放弃补抓"
                    return
            prior = []
            for it in RunStore.load_turns(ROOT, rid):
                if it.get("id") == tid:
                    break
                if it.get("agent") == name:
                    prior.append(it.get("prompt") or "")
            out = fetch(raw.get("prompt") or "", prior_prompts=prior)
        except Exception:
            out = ""
        if not out:
            with LOCK:
                if STATE["run_id"] == rid:
                    STATE["status"] = f"{tid} 暂未抓到，稍后重试"
            return
        extra = dict(raw.get("extra") or {})
        reason = str(extra.get("reason") or "")
        extra.update({
            "len": len(out),
            "reason": "",
            "recovered": True,
            "recovered_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "original_status": "timeout",
            "original_reason": reason,
        })
        store.patch_turn(tid, output=out, status="ok", extra=extra)
        store.rebuild_transcript()
        with open(os.path.join(store.dir, "raw", f"{tid}.txt"), "w", encoding="utf-8") as f:
            f.write(out)
        with LOCK:
            if STATE["run_id"] != rid:
                return
            arr = STATE["turns"]
            idx = next((i for i, x in enumerate(arr) if x.get("id") == tid), -1)
            if idx >= 0:
                arr[idx].update({"status": "ok", "output": out, "reason": ""})
            STATE["status"] = f"已自动补抓 {tid}（{len(out)} 字）"
            # 补的是最后一轮：接着往下轮，否则下一条会拿旧话重发
            if idx >= 0 and idx == len(arr) - 1:
                STATE["last_output"] = out
                STATE["speaker"] = relay.other(name)
                STATE["status"] = f"已自动补抓 {tid}，轮到 {STATE['speaker']}"
        _sync_active()

    def on_retro(self, store=None, quiet=False):
        """研讨会结束：两个模型各写三条复盘，追加到角色成长记录。"""
        store = store or self.store
        if not store:
            self.set_status("还没有可复盘的研讨会")
            return
        topic = ""
        try:
            with open(os.path.join(store.dir, "bind.json"), encoding="utf-8") as f:
                topic = json.load(f).get("topic", "")
        except Exception:
            pass
        if not quiet:
            with LOCK:
                speaker = STATE["speaker"]
                last = STATE["last_output"]
        results = {}
        for name in ("doubao", "workbuddy"):
            self.set_status(f"复盘：{name} 正在写成长记录…")
            try:
                turn = self._ask(name, relay.retro_prompt(name),
                                 direct=True, quiet=quiet, store=store, timeout=90)
            except Exception as e:
                results[name] = f"error: {e}"
                continue
            if turn and turn.status == "ok" and (turn.output or "").strip():
                try:
                    memory.append_growth(name, topic or "未命名", turn.output)
                    results[name] = "ok"
                except Exception as e:
                    results[name] = f"write_error: {e}"
            else:
                results[name] = turn.status if turn else "fail"
        if quiet:
            self.set_status("上一场复盘完成，可以开始新对话")
            return
        with LOCK:
            STATE["speaker"] = speaker
            STATE["last_output"] = last
            STATE["status"] = "复盘完成：" + "，".join(f"{n}={r}" for n, r in results.items())
        _sync_active()

    # ---------- W8：分叉 / 合并 / 互评 / 分歧 ----------
    @staticmethod
    def _child_bind(parent, lane):
        if parent is None:
            return "", ""
        for item in load_bind(parent.dir)["lanes"]:
            if item["lane"] == lane:
                return item.get("session_id") or "", item.get("title") or ""
        return "", ""

    @staticmethod
    def _new_child(parent, lane, task, fork_seq):
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        child = RunStore(ROOT)
        meta = RunMeta(run_id=child.run_id, kind="direct", parent_id=parent.run_id,
                       fork_seq=fork_seq, origin_lane=lane, state="running",
                       topic=(task or "")[:120], created_at=now, updated_at=now)
        meta.save(child.dir)
        child.meta = meta
        sid, title = Worker._child_bind(parent, lane)
        child.bind({
            "topic": meta.topic, "at": now, "ts": int(time.time()),
            "lanes": [{"lane": lane, "session_id": sid, "title": title}],
            "broadcast_shared": [],
        })
        return child

    def on_fork(self, payload):
        parent = self.store
        if parent is None:
            self.set_status("没有可分叉的主线")
            return
        meta = RunMeta.load(parent.dir, parent.run_id)
        if meta.kind != "discuss":
            self.set_status("direct run 不可再分叉")
            return
        if meta.state != "running":
            self.set_status(f"主线状态 {meta.state}，不可分叉")
            return
        tasks = payload.get("tasks") or {}
        a = (tasks.get("doubao") or "").strip()
        b = (tasks.get("workbuddy") or "").strip()
        if not a or not b:
            self.set_status("两侧任务都必填")
            return
        fork_seq = parent.n + 1
        made = []
        try:
            cd = self._new_child(parent, "doubao", a, fork_seq)
            made.append(cd)
            cw = self._new_child(parent, "workbuddy", b, fork_seq)
            made.append(cw)
            rec = parent.write_turn({
                "kind": "fork", "lane": "host", "agent": "host", "status": "ok",
                "output": f"分叉：豆包「{a[:40]}」/ WB「{b[:40]}」",
                "fork_ref": [cd.run_id, cw.run_id],
            }, next_state="frozen")
            if rec.get("seq") != fork_seq:
                raise RuntimeError("fork_seq 与分叉点不一致")
        except Exception as e:
            for c in made:
                shutil.rmtree(c.dir, ignore_errors=True)
                with LOCK:
                    RUNS.pop(c.run_id, None)
            parent.set_state("running")
            _sync_active()
            self.set_status(f"分叉失败：{e}")
            return
        _ensure_run(cd.run_id, cd)
        _ensure_run(cw.run_id, cw)
        with LOCK:
            rec_parent = RUNS.get(parent.run_id)
            if rec_parent is not None:
                rec_parent["state"] = "frozen"
        _sync_active()
        self.set_status("已分叉，两条 lane 开始执行…")
        # 单执行 Worker 串行驱动两条 lane；数据与队列仍按 run 隔离
        self._ask("doubao", a, direct=True, store=cd)
        self._ask("workbuddy", b, direct=True, store=cw)
        self.set_status("两侧已产出，等待合并")

    @staticmethod
    def _snapshot_text(snapshots: dict) -> str:
        parts = []
        for lane in ("doubao", "workbuddy"):
            path = snapshots.get(lane)
            turns = []
            if path and os.path.isfile(path):
                turns = verify_snapshot(path).get("turns") or []
            body = "\n\n".join((t.get("output") or "").strip() for t in turns).strip()
            parts.append(f"【{'豆包' if lane == 'doubao' else 'WB'}】\n{body or '（无产出）'}")
        return "\n\n".join(parts)

    def _review_lane(self, lane, snapshots, child_store):
        prompt = (
            "只做一次互评，不要继续原任务，也不要改写任何产出。下面是分叉期间两条 lane 的冻结产出：\n\n"
            + self._snapshot_text(snapshots)
            + "\n\n只输出一个 JSON 对象，不要输出 JSON 之外的任何文字：\n"
            '{"blocking": [{"type": "事实错误|与主线前提矛盾|违反老板约束|不可执行", '
            '"detail": "一句话"}], "minor": ["一句话"], "verdict": "统一|分歧"}\n'
            "blocking 只允许上面四类；其余问题一律放进 minor。"
        )
        turn = self._ask(lane, prompt, quiet=True, persist=False,
                         store=child_store, timeout=180)
        if turn is None or turn.status != "ok":
            raise RuntimeError(f"{lane} 互评失败：{getattr(turn, 'status', 'no-turn')}")
        text = turn.output or ""
        i, j = text.find("{"), text.rfind("}")
        if i < 0 or j <= i:
            raise RuntimeError(f"{lane} 互评不是 JSON")
        data = json.loads(text[i:j + 1])
        if not isinstance(data, dict):
            raise RuntimeError(f"{lane} 互评结构不对")
        return data

    @staticmethod
    def _judge_reviews(reviews: dict):
        blocking, minor = [], []
        for lane, rev in reviews.items():
            items = rev.get("blocking") or []
            if isinstance(items, (str, dict)):
                items = [items]
            for it in items:
                text = (str(it.get("type") or it.get("detail") or "")
                        if isinstance(it, dict) else str(it))
                entry = {"lane": lane, "item": it}
                if any(k in text for k in BLOCKING_KINDS):
                    blocking.append(entry)
                else:
                    minor.append(entry)
            more = rev.get("minor") or []
            if isinstance(more, (str, dict)):
                more = [more]
            for it in more:
                minor.append({"lane": lane, "item": it})
        return ("disputed" if blocking else "unified"), blocking, minor

    @staticmethod
    def _merge_summary(snapshots: dict) -> str:
        parts = ["合并：两侧已统一。"]
        for lane in ("doubao", "workbuddy"):
            path = snapshots.get(lane)
            turns = verify_snapshot(path).get("turns") or [] if path else []
            body = "\n\n".join((t.get("output") or "").strip() for t in turns).strip()
            parts.append(f"【{'豆包' if lane == 'doubao' else 'WB'}】\n{body[:1500] or '（无产出）'}")
        return "\n\n".join(parts)

    def on_merge(self, payload):
        parent = self.store
        pid = payload.get("parent_id") or ""
        if parent is None or parent.run_id != pid:
            self.set_status("合并的 parent 不是当前主线")
            return
        reason = _merge_block_reason(pid)
        if reason:
            self.set_status("合并前置不满足：" + reason)
            return
        fork, children = _fork_children(pid)
        fork_seq = int(fork["seq"])
        snapshots = {}
        try:
            for lane, cid in children.items():
                path = os.path.join(parent.dir, "snapshots",
                                    f"{fork_seq:04d}-{lane}.json")
                if os.path.isfile(path):
                    verify_snapshot(path)
                else:
                    child = RunStore(ROOT, run_id=cid)
                    path = parent.write_snapshot(
                        fork_seq, lane, turns=child._lane_turns(lane), run_id=cid)
                snapshots[lane] = path
        except Exception as e:
            self.set_status(f"快照冻结失败：{e}")
            return
        self.set_status("快照已冻结，两侧互评中…")
        try:
            reviews = {}
            for lane, cid in children.items():
                reviews[lane] = self._review_lane(
                    lane, snapshots, RunStore(ROOT, run_id=cid))
        except Exception as e:
            self.set_status(f"互评失败，主线保持 frozen：{e}")
            return
        verdict, blocking, minor = self._judge_reviews(reviews)
        merge_seq = parent.n + 1
        summary = (self._merge_summary(snapshots) if verdict == "unified"
                   else "合并：互评判分歧，等待老板选择")
        data = {
            "merge_seq": merge_seq,
            "fork_seq": fork_seq,
            "parent_id": pid,
            "state": verdict,
            "chosen": None,
            "children": children,
            "snapshots": {lane: os.path.relpath(path, parent.dir)
                          for lane, path in snapshots.items()},
            "reviews": reviews,
            "blocking": blocking,
            "minor": minor,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        parent.write_merge(merge_seq, data)
        next_state = "running" if verdict == "unified" else "disputed"
        parent.write_turn({
            "kind": "merge", "lane": "host", "agent": "host", "status": "ok",
            "output": summary,
            "fork_ref": [children["doubao"], children["workbuddy"]],
        }, next_state=next_state)
        for cid in children.values():
            RunStore(ROOT, run_id=cid).set_state("merged")
        with LOCK:
            rec = RUNS.get(pid)
            if rec is not None:
                rec["state"] = next_state
            for cid in children.values():
                cr = RUNS.get(cid)
                if cr is not None:
                    cr["state"] = "merged"
                    cr["busy"] = False
                    for lane in cr["lanes"].values():
                        lane["busy"] = False
                        lane["pending"] = 0
            if verdict == "unified":
                STATE["last_output"] = summary
                STATE["speaker"] = "doubao"
                STATE["stopping"] = False
        _sync_active()
        self.set_status("合并完成：统一，继续讨论" if verdict == "unified"
                        else "互评判分歧，等待老板选择")

    def on_dispute(self, payload):
        parent = self.store
        pid = payload.get("parent_id") or ""
        choice = payload.get("choice") or ""
        if parent is None or parent.run_id != pid:
            self.set_status("裁决的 parent 不是当前主线")
            return
        if choice not in ("A", "B", "REOPEN"):
            self.set_status("choice 只能是 A / B / REOPEN")
            return
        meta = RunMeta.load(parent.dir, parent.run_id)
        if meta.state != "disputed":
            self.set_status(f"主线不是 disputed（当前 {meta.state}）")
            return
        merges = [r for r in parent.records() if r.get("kind") == "merge"]
        if not merges:
            self.set_status("找不到待裁决的 merge 记录")
            return
        seq = int(merges[-1]["seq"])
        data = parent.read_merge(seq)
        data["chosen"] = choice
        data["state"] = "chosen"
        data["decided_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        parent.write_merge(seq, data)
        if choice in ("A", "B"):
            lane = "doubao" if choice == "A" else "workbuddy"
            path = data.get("snapshots", {}).get(lane)
            if path:
                path = os.path.join(parent.dir, path)
                body = "\n\n".join(
                    (t.get("output") or "").strip()
                    for t in verify_snapshot(path).get("turns") or []).strip()
                with LOCK:
                    STATE["last_output"] = body
                    STATE["speaker"] = relay.other(lane)
        parent.set_state("running")
        with LOCK:
            rec = RUNS.get(pid)
            if rec is not None:
                rec["state"] = "running"
                rec["busy"] = False
                rec["stopping"] = False
        _sync_active()
        self.set_status({"A": "已采豆包，主线继续", "B": "已采 WB，主线继续",
                         "REOPEN": "已回研讨会，主线继续"}[choice])

    def on_fork_cancel(self, payload):
        parent = self.store
        pid = payload.get("parent_id") or ""
        if parent is None or parent.run_id != pid:
            self.set_status("取消分支的 parent 不是当前主线")
            return
        reason = _cancel_block_reason(pid)
        if reason:
            self.set_status("取消分支被拒：" + reason)
            return
        _, children = _fork_children(pid)
        for cid in children.values():
            _drain_queue(cid)
            RunStore(ROOT, run_id=cid).set_state("merged")
            with LOCK:
                cr = RUNS.get(cid)
                if cr is not None:
                    cr["state"] = "merged"
                    cr["busy"] = False
        parent.set_state("running")
        with LOCK:
            rec = RUNS.get(pid)
            if rec is not None:
                rec["state"] = "running"
        _sync_active()
        self.set_status("已取消分支，两条 lane 已释放")

    def on_conclude(self, payload):
        parent = self.store
        rid = payload.get("run_id") or ""
        if parent is None or parent.run_id != rid:
            self.set_status("收口的 run 不是当前 run")
            return
        meta = RunMeta.load(parent.dir, parent.run_id)
        if meta.kind != "discuss":
            self.set_status("只有主线可以收口")
            return
        if meta.state in ("frozen", "disputed"):
            _, children = _fork_children(rid)
            for cid in children.values():
                RunStore(ROOT, run_id=cid).set_state("merged")
                with LOCK:
                    cr = RUNS.get(cid)
                    if cr is not None:
                        cr["state"] = "merged"
                        cr["busy"] = False
        note = (payload.get("note") or "本轮工作收口").strip()
        parent.write_turn({
            "kind": "conclude", "lane": "host", "agent": "host", "status": "ok",
            "output": note,
        }, next_state="running")
        with LOCK:
            rec = RUNS.get(rid)
            if rec is not None:
                rec["state"] = "running"
        _sync_active()
        self.set_status("已收口，随时可以接着谈")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _role(self):
        """本机 UI 不带凭据=老板；带组长凭据=leader；错误凭据=拒绝。"""
        return role_from_auth(self.headers.get("Authorization") or "")

    def _local_request_ok(self):
        """只接受本机 UI 的请求：Host 必须是 127.0.0.1/localhost，
        浏览器带 Origin 时必须同源。挡住 DNS rebinding 与跨站 POST。"""
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        host = (self.headers.get("Host") or "").strip().lower()
        if host and host not in hosts:
            return False
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin and origin not in {f"http://{h}" for h in hosts}:
            return False
        return True

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._local_request_ok():
            self._json({"ok": False, "error": "forbidden origin"}, 403)
            return
        path = self.path.split("?")[0]
        role = self._role()
        if path.startswith("/api/") and role is None:
            self._json({"ok": False, "error": "凭据无效"}, 401)
            return
        if path in ("/", "/index.html"):
            with open(os.path.join(WEB, "index.html"), "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/sessions":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            target = (q.get("target") or [""])[0]
            if target not in ("doubao", "workbuddy"):
                self._json({"error": "unknown target"}, 400)
                return
            # Playwright 的同步对象只能在创建它的线程里用，所以借 worker 线程跑
            ev = threading.Event()
            box = {}
            CMD.put(("sessions", (target, ev, box)))
            ev.wait(25)
            if not box:
                self._json({"ok": False, "error": "后台忙，等一轮跑完再刷新"})
                return
            if "error" in box:
                self._json({"ok": False, "error": box["error"]})
                return
            self._json({"ok": True, "items": box["items"], "current": box["current"]})
            return
        if path == "/api/models":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            target = (q.get("target") or [""])[0]
            if target not in ("doubao", "workbuddy"):
                self._json({"error": "unknown target"}, 400)
                return
            refresh = (q.get("refresh") or [""])[0].lower() in ("1", "true", "yes")
            if not refresh:
                with LOCK:
                    c = MODEL_CACHE.get(target)
                    if c and c.get("items") and time.time() - c.get("at", 0) < MODEL_TTL:
                        self._json({"ok": True,
                                    "current": STATE["models"].get(target, ""),
                                    "items": c["items"], "cached": True})
                        return
            ev = threading.Event()
            box = {}
            CMD.put(("models", (target, ev, box)))
            ev.wait(20)
            if not box:
                self._json({"ok": False, "error": "后台忙，等一轮跑完再试"})
                return
            if "error" in box:
                self._json({"ok": False, "error": box["error"]})
                return
            self._json({"ok": True, "current": box.get("current", ""),
                        "items": box.get("items", []), "cached": False})
            return
        if path == "/api/memory":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            kind = (q.get("kind") or ["agent"])[0]
            target = (q.get("target") or [""])[0]
            if kind == "project":
                text = memory.read("projects", memory.DEFAULT_PROJECT)
            elif kind == "agent" and target in ("doubao", "workbuddy"):
                text = memory.read("agents", target)
            else:
                self._json({"ok": False, "error": "参数不对"}, 400)
                return
            self._json({"ok": True, "kind": kind, "target": target, "text": text})
            return
        if path == "/api/state":
            _sync_active()
            with LOCK:
                rid = STATE.get("run_id") or ""
                STATE["pending"] = (int(PENDING.get(rid, 0))
                                    if FORK and rid else CMD.qsize())
                data = dict(STATE)
                if FORK:
                    data["active_run"] = rid
            if FORK:
                data["runs"] = _public_runs()
            data["role"] = role
            self._json(data)
            return
        if path == "/api/runs":
            self._json({"ok": True, "items": RunStore.list_runs(ROOT)})
            return
        if path == "/api/sponsors":
            try:
                data = sponsors.load()
            except Exception as e:
                self._json({"ok": False, "error": f"赞助名单读取失败：{e}"})
                return
            self._json({"ok": True, **data})
            return
        if path == "/api/run":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            rid = (q.get("id") or [""])[0]
            if not rid:
                self._json({"ok": False, "error": "缺 id"}, 400)
                return
            bind = load_bind(os.path.join(ROOT, "runs", rid))
            view = RunStore.load_merged_view(ROOT, rid)
            self._json({"ok": True, "run_id": rid, "bind": bind_sessions(bind),
                        "turns": view["turns"], "merged": view["merged"]})
            return
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        if not self._local_request_ok():
            self._json({"ok": False, "error": "forbidden origin"}, 403)
            return
        path = self.path.split("?")[0]
        role = self._role()
        if role is None:
            self._json({"ok": False, "error": "凭据无效"}, 401)
            return
        if role == "leader" and path in LEADER_BLOCKED:
            self._json({"ok": False, "error": "该操作仅老板可用"}, 403)
            return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            payload = {}

        if path == "/api/bind":
            with LOCK:
                MODEL_CACHE.pop(payload.get("target", ""), None)
            CMD.put(("bind", payload.get("target", "")))
        elif path == "/api/model":
            target = payload.get("target", "")
            name = (payload.get("name") or "").strip()
            if target not in ("doubao", "workbuddy") or not name:
                self._json({"ok": False, "error": "参数不对"}, 400)
                return
            ev = threading.Event()
            box = {}
            CMD.put(("model", (target, name, ev, box)))
            ev.wait(20)
            if not box:
                self._json({"ok": False, "error": "后台忙，等一轮跑完再试"})
                return
            if "error" in box:
                self._json({"ok": False, "error": box["error"]})
                return
            self._json({"ok": True, "current": box.get("current", "")})
            return
        elif path == "/api/auto":
            on = bool(payload.get("on"))
            with LOCK:
                STATE["auto"] = on
                STATE["auto_rounds"] = 0
                STATE["auto_sign"] = 0
                STATE["auto_stop"] = None
                STATE["status"] = "自动模式已开启" if on else "自动模式已关闭"
            self._json({"ok": True, "auto": on})
            return
        elif path == "/api/memory":
            kind = payload.get("kind")
            target = payload.get("target", "")
            text = payload.get("text", "")
            if not isinstance(text, str):
                self._json({"ok": False, "error": "参数不对"}, 400)
                return
            try:
                if kind == "project":
                    memory.write("projects", memory.DEFAULT_PROJECT, text)
                elif kind == "agent" and target in ("doubao", "workbuddy"):
                    memory.write("agents", target, text)
                else:
                    self._json({"ok": False, "error": "参数不对"}, 400)
                    return
            except ValueError as e:
                self._json({"ok": False, "error": str(e)}, 400)
                return
            except Exception as e:
                self._json({"ok": False, "error": str(e)}, 500)
                return
            self._json({"ok": True})
            return
        elif path == "/api/start":
            topic = (payload.get("topic") or "").strip()
            if not topic:
                self._json({"error": "空话题"}, 400)
                return
            # 开新话题是权威指令：清掉队列里的一切，解除停止状态
            _drain_queue(None)
            _reset_pending()
            CANCEL.clear()
            CMD.put(("start", {"topic": topic, "bind": payload.get("bind"),
                               "role": role}))
        elif path == "/api/doubao_mode":
            m = payload.get("mode", "")
            if m not in ("headless", "visible"):
                self._json({"ok": False, "error": "mode 只能 headless / visible"}, 400)
                return
            CMD.put(("doubao_mode", m))
        elif path == "/api/open":
            target = payload.get("target", "")
            sid = payload.get("id", "")
            if target not in ("doubao", "workbuddy") or not sid:
                self._json({"ok": False, "error": "参数不对"}, 400)
                return
            CMD.put(("open", {"target": target, "id": sid}))
        elif path == "/api/retro":
            with LOCK:
                rid = STATE["run_id"]
            if not rid:
                self._json({"ok": False, "error": "还没有可复盘的研讨会"}, 400)
                return
            CMD.put(("retro", {}))
            self._json({"ok": True, "queued": True})
            return
        elif path == "/api/fork":
            if not FORK:
                self._json({"ok": False, "error": "PB_FORK 未开启"}, 400)
                return
            pid = (payload.get("parent_id") or "").strip()
            tasks = payload.get("tasks") or {}
            a = (tasks.get("doubao") or "").strip()
            b = (tasks.get("workbuddy") or "").strip()
            if not a or not b:
                self._json({"ok": False, "error": "两侧任务都必填"}, 400)
                return
            with LOCK:
                active = STATE.get("run_id") or ""
                busy = bool(STATE.get("busy"))
            if pid != active:
                self._json({"ok": False, "error": "parent 不是当前主线"}, 409)
                return
            if busy:
                self._json({"ok": False, "error": "主线正在生成，稍后再分叉"}, 409)
                return
            meta = RunMeta.load(os.path.join(ROOT, "runs", pid), pid)
            if meta.kind != "discuss" or meta.state != "running":
                self._json({"ok": False, "error": f"主线状态 {meta.state}，不可分叉"}, 409)
                return
            CMD.put(("fork", {"parent_id": pid,
                              "tasks": {"doubao": a, "workbuddy": b},
                              "run_id": pid}))
            self._json({"ok": True, "queued": True})
            return
        elif path == "/api/merge":
            if not FORK:
                self._json({"ok": False, "error": "PB_FORK 未开启"}, 400)
                return
            pid = (payload.get("parent_id") or "").strip()
            with LOCK:
                active = STATE.get("run_id") or ""
            if pid != active:
                self._json({"ok": False, "error": "parent 不是当前主线"}, 409)
                return
            reason = _merge_block_reason(pid)
            if reason:
                self._json({"ok": False, "error": reason}, 409)
                return
            CMD.put(("merge", {"parent_id": pid, "run_id": pid}))
            self._json({"ok": True, "queued": True})
            return
        elif path == "/api/dispute":
            if not FORK:
                self._json({"ok": False, "error": "PB_FORK 未开启"}, 400)
                return
            pid = (payload.get("parent_id") or "").strip()
            choice = (payload.get("choice") or "").strip().upper()
            if choice not in ("A", "B", "REOPEN"):
                self._json({"ok": False, "error": "choice 只能是 A / B / REOPEN"}, 400)
                return
            meta = RunMeta.load(os.path.join(ROOT, "runs", pid), pid)
            if meta.state != "disputed":
                self._json({"ok": False, "error": f"主线不是 disputed（{meta.state}）"}, 409)
                return
            CMD.put(("dispute", {"parent_id": pid, "choice": choice, "run_id": pid}))
            self._json({"ok": True, "queued": True})
            return
        elif path == "/api/fork/cancel":
            if not FORK:
                self._json({"ok": False, "error": "PB_FORK 未开启"}, 400)
                return
            pid = (payload.get("parent_id") or "").strip()
            with LOCK:
                active = STATE.get("run_id") or ""
            if pid != active:
                self._json({"ok": False, "error": "parent 不是当前主线"}, 409)
                return
            reason = _cancel_block_reason(pid)
            if reason:
                self._json({"ok": False, "error": reason}, 409)
                return
            CMD.put(("fork_cancel", {"parent_id": pid, "run_id": pid}))
            self._json({"ok": True, "queued": True})
            return
        elif path == "/api/conclude":
            if not FORK:
                self._json({"ok": False, "error": "PB_FORK 未开启"}, 400)
                return
            rid = (payload.get("run_id") or "").strip()
            with LOCK:
                active = STATE.get("run_id") or ""
            rid = rid or active
            if not rid or rid != active:
                self._json({"ok": False, "error": "只能给当前 run 收口"}, 409)
                return
            CMD.put(("conclude", {"run_id": rid,
                                  "note": payload.get("note") or ""}))
            self._json({"ok": True, "queued": True})
            return
        elif path == "/api/next":
            with LOCK:
                busy = STATE["busy"]
                active = STATE.get("run_id") or ""
                rid = (payload.get("run_id") or "").strip() or active
                pending = int(PENDING.get(rid, 0)) if rid else 0
            data = {
                "interject": payload.get("interject", ""),
                "bind": payload.get("bind") or {},
                "role": role,
                "run_id": rid,
            }
            if FORK:
                with LOCK:
                    known = (not rid) or rid == active or rid in RUNS
                if not known:
                    self._json({"ok": False, "error": "unknown run_id"}, 400)
                    return
                if pending > 0:
                    self._json({"ok": False, "error": "该 run 已有一条指令在排队"}, 409)
                    return
                _queue_next(data)
            else:
                if not CMD.empty():
                    self._json({"ok": False, "error": "已有一条指令在排队"}, 409)
                    return
                data.pop("run_id", None)
                CMD.put(("next", data))
            if busy:
                self._json({"ok": True, "queued": True})
                return
        elif path == "/api/approve":
            # 老板专属：把「批准开工」记进当前会议，作为最终裁定的服务端凭据。
            note = (payload.get("note") or "").strip()
            with LOCK:
                rid = STATE["run_id"]
            if not rid:
                self._json({"ok": False, "error": "还没有进行中的会议"}, 400)
                return
            CMD.put(("host", {
                "text": "老板批准开工" + (("：" + note) if note else ""),
                "agent": "host",
            }))
            self._json({"ok": True})
            return
        elif path == "/api/new":
            # 新对话是权威指令：丢掉排队，下一条消息重新开 run
            _drain_queue(None)
            _reset_pending()
            CANCEL.clear()
            CMD.put(("new", {}))
        elif path == "/api/stop":
            if FORK:
                request_rid = (payload.get("run_id") or "").strip()
                with LOCK:
                    active = STATE.get("run_id") or ""
                    rid = request_rid or active
                    rec = RUNS.get(rid) if rid else None
                    is_active = bool(rid) and rid == active
                    busy = bool(STATE["busy"]) if is_active else bool(
                        (rec or {}).get("busy"))
                if not rid:
                    self._json({"ok": True, "stopping": False})
                    return
                if rec is None and not is_active:
                    self._json({"ok": False, "error": "unknown run_id"}, 400)
                    return
                # 只丢这个 run 的排队指令，另一条 run 的不受影响
                _drain_queue(rid)
                with LOCK:
                    PENDING[rid] = 0
                    for key in [k for k in PENDING_LANES if k[0] == rid]:
                        PENDING_LANES[key] = 0
                    if rec is not None:
                        rec["stopping"] = busy
                        rec["pending"] = 0
                        for lane in rec["lanes"].values():
                            lane["pending"] = 0
                    stopping = busy
                    if is_active and STATE["busy"]:
                        STATE["stopping"] = True
                        p = STATE.get("progress")
                        if p:
                            p = dict(p)
                            p["phase"] = "stopping"
                            p["label"] = "正在停止"
                            p["step"] = ""
                            p["source"] = "fallback"
                            STATE["progress"] = p
                ev = _run_events(rid)
                ev["cancel"].set()
                ev["stop"].set()
                if is_active:
                    CANCEL.set()
                    STOP.set()
                    CMD.put(("noop", {"run_id": rid}))
                _sync_active()
                self._json({"ok": True, "stopping": stopping})
                return
            while not CMD.empty():
                try:
                    CMD.get_nowait()
                except queue.Empty:
                    break
            stopping = False
            with LOCK:
                stopping = bool(STATE["busy"])
                if stopping:
                    STATE["stopping"] = True
                    p = STATE.get("progress")
                    if p:
                        p = dict(p)
                        p["phase"] = "stopping"
                        p["label"] = "正在停止"
                        p["step"] = ""
                        p["source"] = "fallback"
                        STATE["progress"] = p
            CANCEL.set()
            STOP.set()
            CMD.put(("noop", ""))
            self._json({"ok": True, "stopping": stopping})
            return
        else:
            self._json({"error": "not found"}, 404)
            return
        self._json({"ok": True})


DESK_LOG = str(config.RUNTIME_DIR / "desk.log")
WATCHDOG = {"started": False}
RECOVER = {}             # "run_id/tid" -> {"tries", "next", "first", "gave_up"}
RECOVER_MAX = 60         # 单条最多试 60 次
RECOVER_TTL = 30 * 60    # 超过 30 分钟不再试


def _desk_log(msg):
    try:
        os.makedirs(os.path.dirname(DESK_LOG), exist_ok=True)
        with open(DESK_LOG, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass


def _desk_watchdog():
    """豆包桌面端掉线就自动拉回来，并把掉线/恢复时间记进 desk.log。"""
    from patchbay import _desk
    was_up = True
    while True:
        time.sleep(5)
        try:
            up = _desk.port_alive(timeout=0.5)
        except Exception:
            up = False
        if up:
            was_up = True
            continue
        if was_up:
            _desk_log(f"{config.DOUBAO_CDP_PORT} 掉线，开始拉起桌面端")
            was_up = False
        try:
            ok, why = _desk.ensure(wait=45)
        except Exception as e:
            ok, why = False, str(e)
        _desk_log(f"桌面端拉起{'成功' if ok else '失败：' + why}")
        if ok:
            was_up = True
        else:
            time.sleep(30)


def _recover_watchdog():
    """定时扫描当前 run：豆包回合超时且没文本时，自动从页面补抓。

    ask() 在 15 分钟到期才落盘，所以这里补的是“回答其实已经生成、
    只是当时没匹配上”的那一类。补抓走 Worker 队列，不并发操作页面。
    """
    while True:
        time.sleep(15)
        try:
            with LOCK:
                rid = STATE.get("run_id") or ""
                busy = bool(STATE.get("busy"))
                turns = list(STATE.get("turns") or [])
            queued = CMD.qsize() + (DISPATCH.qsize() if FORK else 0)
            if not rid or busy or queued or STOP.is_set():
                continue
            now = time.time()
            for t in reversed(turns):     # 最新的超时回合最可能还在页面上
                if t.get("agent") != "doubao":
                    continue
                if t.get("status") != "timeout" or (t.get("output") or "").strip():
                    continue
                k = f"{rid}/{t.get('id')}"
                st = RECOVER.setdefault(k, {"tries": 0, "first": now})
                if st["tries"] >= RECOVER_MAX or now - st["first"] > RECOVER_TTL:
                    if not st.get("gave_up"):
                        st["gave_up"] = True
                        with LOCK:
                            STATE["status"] = (
                                f"{t.get('id')} 自动补抓失败，回答可能已不在页面上"
                            )
                    continue
                if now < st.get("next", 0):
                    continue
                st["tries"] += 1
                st["next"] = now + (15 if st["tries"] <= 8 else 60)
                with LOCK:
                    STATE["status"] = f"豆包上一条超时，正在自动补抓 {t.get('id')}…"
                CMD.put(("recover", {"run_id": rid, "tid": t.get("id")}))
                break
        except Exception:
            pass


def start_server(port=None):
    """起服务并把 serve_forever 丢到后台线程，返回 srv。桌面壳用这个。"""
    global WORKER
    memory.ensure()
    os.makedirs(config.RUNTIME_DIR, exist_ok=True)
    try:
        from patchbay import _edge
        STATE["doubao_mode"] = _edge.mode()
    except Exception:
        STATE["doubao_mode"] = "visible"
    if FORK:
        threading.Thread(target=_dispatch_loop, daemon=True).start()
    WORKER = Worker()
    WORKER.start()
    ensure_leader_token()
    if not WATCHDOG["started"]:
        WATCHDOG["started"] = True
        threading.Thread(target=_desk_watchdog, daemon=True).start()
        threading.Thread(target=_recover_watchdog, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", port or PORT), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"Patchbay UI: http://127.0.0.1:{port or PORT}", flush=True)
    print("组长凭据：" + ("环境变量 PB_LEADER_TOKEN"
                       if os.environ.get("PB_LEADER_TOKEN") else LEADER_TOKEN_FILE),
          flush=True)
    return srv


def main():
    start_server()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
