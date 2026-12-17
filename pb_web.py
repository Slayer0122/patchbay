"""Patchbay 本地 Web UI（v1）。

启动：
    python pb_web.py
然后浏览器打开 http://127.0.0.1:8765
"""

import json
import logging
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

from patchbay import relay, auto as automode, config, sponsors, _proc, upstream, ctx  # noqa: E402
from patchbay import _wb  # noqa: E402
from patchbay.adapters.base import Turn, error_kind_of, layer_of  # noqa: E402
from patchbay import decide, gateway  # noqa: E402
from patchbay.tools import runtime as tool_runtime  # noqa: E402
from patchbay.tools.guard import Workspace as ToolWorkspace  # noqa: E402
from patchbay.store import (  # noqa: E402
    DRIVER_DEFAULT, DRIVERS, RunMeta, RunStore, bind_lanes, bind_sessions,
    driver_for, fork_enabled, lane_driver, load_bind,
    occupation_map, verify_snapshot, _writer_for,
)

PORT = config.UI_PORT
WEB = str(config.WEB_DIR)
LOCK = threading.Lock()

# 步 7：同一 driver 的两槽（或不同 run 的同一 driver）共享同一个客户端页面/上游，
# 整条 _ask_now 执行路径按 driver 串行；不同 driver 互不阻塞。
DRIVER_LOCKS = {}
DRIVER_LOCKS_GUARD = threading.Lock()


def _driver_lock(drv):
    key = str(drv or "").strip()
    if not key:
        return None
    with DRIVER_LOCKS_GUARD:
        lk = DRIVER_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            DRIVER_LOCKS[key] = lk
        return lk
WORKER = None   # 服务端只用一个 Worker，/api/sessions 也要借它的适配器

STATE = {
    "status": "未开始",
    "run_id": "",
    "bound": {},
    "models": {"doubao": "", "workbuddy": ""},
    # 每个槽位当前 STATE["models"] 里的值属于哪个 driver：driver 变了旧值就不算数
    "model_drivers": {"doubao": "", "workbuddy": ""},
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
    # 连续非 ok 轮计数（规格 §5.3 熔断）：lane -> {layer, kind, n}
    "auto_fail": {},
    # 最近一次 plan() 结果，前端按它渲染失败提示与按钮
    "fail_hint": None,
}

# 模型选项缓存：打开一次 harness 菜单要几秒，10 分钟内直接复用
MODEL_CACHE = {}
MODEL_TTL = 600

CMD = queue.Queue()
CANCEL = threading.Event()
STOP = threading.Event()

# V2：创建流程串行化（检查→建目录→写 bind→登记 RUNS 同一临界区）
CREATE_LOCK = threading.Lock()
CREATE_ACTIVE = False   # 已受理但尚未完成登记的创建请求（防并发双建）
# V2：删除流程串行化（校验→删目录→清登记）；只删 Patchbay 记录，不动客户端会话
DELETE_LOCK = threading.Lock()
BOOT_AT = time.time()

# 检查更新：读 GitHub Releases（正式版、非预发布、非草稿），不再读 main 分支的 version.json。
# 原因：main 上可能先有 beta/未发布的版本号，按分支读会把 beta 当正式更新推给用户；
# 发布正式版 = 建一个正式（非 prerelease、非 draft）Release，tag 如 v1.1.0。
REPO_SLUG = "Slayer0122/patchbay"
UPDATE_RELEASES_URL = f"https://api.github.com/repos/{REPO_SLUG}/releases?per_page=100"
UPDATE_TIMEOUT = 4
UPDATE_WAIT = UPDATE_TIMEOUT * 2 + 3   # /api/update/check 最多等这两个地址
FALLBACK_VERSION = "1.1.1-beta"
UPDATE_LOCK = threading.Lock()
UPDATE_CANCEL = None      # 正在进行的检查的取消事件
UPDATE_TOKEN = ""         # 发起检查的页面令牌：关弹窗时只取消自己那次
UPDATE_APPLY_LOCK = threading.Lock()
UPDATE_APPLY = {"running": False}   # 正在拉取更新（同一时刻只允许一个）


class SessionBusy(Exception):
    """会话已被其它活跃 run 占用（409 session_busy）。"""

    def __init__(self, run_id: str):
        super().__init__("session_busy")
        self.run_id = run_id


class SessionUnavailable(Exception):
    """harness 未就绪（创建前失败，不建 run）。"""


class SessionMissing(Exception):
    """创建前 get(id) 校验失败：会话不存在/已失效（409，不建 run）。"""

    def __init__(self, lane: str = ""):
        super().__init__("session_missing")
        self.lane = lane

# ---------- 分叉/合并：按 run 登记状态（PB_FORK=1 才启用，旧路径不动） ----------
FORK = fork_enabled()
RUNS = {}            # run_id -> 该 run 的工作副本（活跃 run 由 STATE 同步）
RUN_EVENTS = {}      # run_id -> {"cancel": Event, "stop": Event}
PENDING = {}         # run_id -> 排队中的 next 指令数
PENDING_LANES = {}   # (run_id, lane) -> 排队中的定向指令数
LANE_NAMES = ("doubao", "workbuddy")

# fork 拓扑：control + 两条 lane 各一条常驻线程。队列与 PENDING 共用 LOCK，
# 入队/出队与计数增减在同一临界区，杜绝“先返回 ok 再丢弃”。
QUEUES = {"control": [], "doubao": [], "workbuddy": []}
QCOND = threading.Condition(LOCK)
LANE_OCCUPY = {name: 0 for name in LANE_NAMES}   # 正在驱动该 harness 的线程数
LANE_PATCH = {name: 0 for name in LANE_NAMES}    # 该 harness 上补抓在途数
RUN_ACTIVE = {}                                   # run_id -> 在跑/已入队的 ask 数
RUN_IDLE = threading.Condition(LOCK)

# 工具审批（M2）：tool_call_id -> {"event": Event, "decision": None|"approve"|"deny",
#   "run_id", "lane", "tool", "args", "at", "resolved_at"}
TOOL_APPROVALS = {}
TOOL_APPROVALS_LOCK = threading.Lock()
CORE = None                                       # fork 拓扑下共享的业务对象（不占线程）
LANE_KINDS = {
    "bind", "open", "sessions", "models", "model", "doubao_mode",
    "recover", "resend", "fold", "ask", "fork_lane", "session_check", "rename",
    "switch_desktop", "drop_cdp_adapter",
}
# 只读/辅助查询，不算「有任务在跑」：列会话、列模型、创建前只读校验、丢缓存。
# 它们与真正生成/接力的指令共用同一条 lane 队列，不能因为界面上正在刷新列表
# 就把 /api/session/new、/api/start、/api/new 判成 runs_active，也不能被权威入口清掉。
PASSIVE_QUEUE_KINDS = {"sessions", "models", "session_check", "drop_cdp_adapter"}
RUN_FIELDS = (
    "status", "turns", "speaker", "last_output", "busy", "busy_agent",
    "busy_since", "progress", "stopping", "pending", "auto", "auto_rounds",
    "auto_max", "auto_sign", "auto_stop", "auto_fail", "fail_hint",
)


def _new_run_record(run_id: str, kind: str = "discuss", state: str = "running") -> dict:
    return {
        "run_id": run_id,
        "kind": kind,
        "state": state,
        "parent_id": None,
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
        "auto_fail": {},
        "fail_hint": None,
        "lanes": {name: {"busy": False, "pending": 0}
                  for name in ("doubao", "workbuddy")},
    }


def _ensure_run(run_id: str, store=None) -> dict | None:
    if not FORK or not run_id:
        return None
    with LOCK:
        rec = RUNS.get(run_id)
        meta = getattr(store, "meta", None) if store is not None else None
        if rec is None:
            kind, state = "discuss", "running"
            if meta is not None:
                kind, state = meta.kind, meta.state
            rec = _new_run_record(run_id, kind, state)
            RUNS[run_id] = rec
        if meta is not None:
            rec["parent_id"] = meta.parent_id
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
        rec["pending"] = _pending_for(rid)
        for name, lane in rec["lanes"].items():
            lane["busy"] = bool(rec["busy"] and agent == name)
            lane["pending"] = int(PENDING_LANES.get((rid, name), 0))


def _full_turn_prompt(store, src: dict) -> str:
    """接力/重试取原文：读 turns/<id>.json 的 prompt，不读 STATE 里的 600 字截断版。"""
    tid = str((src or {}).get("id") or "").strip()
    if store is not None and tid:
        try:
            with open(store.turn_path(tid), encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict) and "prompt" in raw:
                return str(raw.get("prompt") or "")
        except Exception:
            pass
    return str((src or {}).get("prompt") or "")


def _tools_enabled_for(drv: str, quiet: bool) -> bool:
    """工具循环只对内置 harness（openai driver）的非 quiet 回合启用，且需显式打开。"""
    try:
        return bool(str(drv) == "openai" and not quiet
                    and getattr(config, "TOOLS_ENABLED", False))
    except Exception:
        return False


def _tool_trace_payload(trace) -> list:
    """落盘/给前端的轨迹裁剪：逐条去掉过长的参数与结果预览。"""
    out = []
    for t in trace or []:
        if not isinstance(t, dict):
            continue
        out.append({
            "id": str(t.get("id") or ""),
            "tool": str(t.get("tool") or ""),
            "args": str(t.get("args") or "")[:600],
            "status": str(t.get("status") or ""),
            "approval": str(t.get("approval") or ""),
            "result_preview": str(t.get("result_preview") or "")[:400],
            "duration_ms": int(t.get("duration_ms") or 0),
            "error": str(t.get("error") or "")[:200],
        })
    return out


def _tool_approver(run_id: str, lane: str, token: str, on_progress=None, should_stop=None):
    """返回给 ToolRuntime 的审批回调：写 pending → 等前端 /api/tool/approve → 超时拒绝。"""
    def _approver(name, args, call_id):
        cid = str(call_id or "") or uuid.uuid4().hex
        ev = threading.Event()
        with TOOL_APPROVALS_LOCK:
            TOOL_APPROVALS[cid] = {
                "event": ev, "decision": None, "run_id": run_id, "lane": lane,
                "tool": name, "args": _tool_args_preview(args),
                "at": time.time(), "resolved_at": None,
            }
        try:
            if on_progress:
                try:
                    on_progress({
                        "phase": "tool", "label": f"等待确认：{name}",
                        "step": f"等待确认：{name}", "steps": [],
                        "source": "tool", "tool": name, "tool_call_id": cid,
                        "pending_approval": True,
                        "elapsed_ms": 0,
                    })
                except Exception:
                    pass
            timeout = max(1, int(getattr(config, "TOOLS_APPROVAL_TIMEOUT", 300) or 300))
            deadline = time.time() + timeout
            while not ev.wait(0.2):
                if should_stop and should_stop():
                    return "deny"
                if time.time() >= deadline:
                    return "timeout"
            got = TOOL_APPROVALS.get(cid, {}).get("decision")
            return "approve" if got == "approve" else "deny"
        finally:
            with TOOL_APPROVALS_LOCK:
                TOOL_APPROVALS.pop(cid, None)
    return _approver


def _tool_args_preview(args) -> str:
    try:
        return json.dumps(args, ensure_ascii=False)[:800]
    except Exception:
        return str(args)[:800]


def _pending_tool_approval() -> dict | None:
    """当前等待审批的工具调用（给 /api/state 用；同一时刻只跑一轮所以最多一条）。"""
    now = time.time()
    with TOOL_APPROVALS_LOCK:
        for cid, rec in TOOL_APPROVALS.items():
            if rec.get("decision"):
                continue
            if now - float(rec.get("at") or 0) > max(
                    1, int(getattr(config, "TOOLS_APPROVAL_TIMEOUT", 300) or 300)):
                continue
            return {"id": cid, "tool": rec.get("tool", ""),
                    "args": rec.get("args", ""), "run_id": rec.get("run_id", ""),
                    "lane": rec.get("lane", ""), "at": rec.get("at")}
    return None


def _tool_approval_decision(call_id: str, decision: str) -> tuple[int, dict]:
    cid = str(call_id or "").strip()
    want = str(decision or "").strip().lower()
    if want in ("approve", "approved", "allow", "yes", "true", "1", "ok"):
        want = "approve"
    elif want in ("deny", "denied", "reject", "no", "false", "0"):
        want = "deny"
    else:
        return 400, {"ok": False, "error": "decision 只能是 approve 或 deny"}
    with TOOL_APPROVALS_LOCK:
        rec = TOOL_APPROVALS.get(cid)
        if rec is None:
            return 404, {"ok": False, "error": "没有等待中的工具调用（可能已超时或已处理）"}
        if rec.get("decision"):
            return 409, {"ok": False, "error": "该工具调用已处理"}
        rec["decision"] = want
        rec["resolved_at"] = time.time()
        rec["event"].set()
    return 200, {"ok": True, "id": cid, "decision": want}


def _prompt_chars_of(send_text) -> int:
    try:
        if isinstance(send_text, (list, tuple)):
            return sum(len(str(m.get("content") or "")) for m in send_text
                       if isinstance(m, dict))
        return len(str(send_text or ""))
    except Exception:
        return 0


def _run_tool_loop(store, name: str, drv: str, send_text, *, model: str = "",
                   timeout: int = 0, on_progress=None, should_stop=None,
                   ev_stop=None, start_ts: float | None = None, ad=None) -> dict:
    """M1/M2：openai 回合的工具循环。

    返回 {"ok": True, "content", "trace", "usage", "model", "finish_reason", "request_id"}
    或 {"ok": False, "trace", "usage", "model", "request_id", "status", "layer", "error_kind", "reason"}。
    调用方（`_ask_now`）在 `ctx.build_view` 之后、最终 turn 落盘之前接入；
    中间的工具消息只存在于本次请求，最终只把用户原文与最终回答写进 ctx。
    """
    cfg_ws = str(getattr(config, "TOOLS_WORKSPACE", "") or "").strip()
    if not cfg_ws:
        cfg_ws = str(config.ROOT)
    try:
        ws = ToolWorkspace(cfg_ws)
    except Exception as exc:
        return {"ok": False, "trace": [], "usage": None, "model": model,
                "request_id": "", "status": "error", "layer": "policy",
                "error_kind": "bad_request", "reason": f"工具工作区不可用：{exc}"}
    approval = str(getattr(config, "TOOLS_APPROVAL", "ask") or "ask").strip().lower()
    run_id = store.run_id if store is not None else ""
    approver = _tool_approver(run_id, name, "", on_progress=on_progress,
                              should_stop=should_stop)
    rt = tool_runtime.ToolRuntime(
        ws, approval=approval,
        max_rounds=int(getattr(config, "TOOLS_MAX_ROUNDS", 20) or 20),
        shell_timeout=int(getattr(config, "TOOLS_SHELL_TIMEOUT", 120) or 120),
        approver=approver, should_stop=should_stop, on_progress=on_progress,
    )
    if ad is None:
        ad = relay.get_adapter(name, "openai")

    def call_model(messages, tools):
        return ad.complete(messages, tools=tools, model=model or None,
                           timeout=timeout, on_progress=on_progress,
                           should_stop=should_stop)

    res = rt.run(send_text, call_model, model=model)
    usage = dict(res.get("usage") or {})
    if start_ts and not usage.get("prompt_chars"):
        # prompt_chars 沿用本轮实际输入的消息字数（多轮工具往返不重复累加历史）
        usage["prompt_chars"] = _prompt_chars_of(send_text)
    trace = list(res.get("trace") or [])
    status = res.get("status")
    if status == "ok":
        return {"ok": True, "content": str(res.get("content") or ""),
                "trace": trace, "usage": usage, "model": str(res.get("model") or model),
                "finish_reason": str(res.get("finish_reason") or ""),
                "request_id": str(res.get("request_id") or "")}
    return {"ok": False, "trace": trace, "usage": usage,
            "model": str(res.get("model") or model),
            "request_id": str(res.get("request_id") or ""),
            "status": "interrupted" if status == "interrupted" else "error",
            "layer": str(res.get("layer") or "upstream"),
            "error_kind": str(res.get("error_kind") or "server_error"),
            "reason": str(res.get("reason") or "工具循环失败")}


def _ctx_header(store, name: str, drv: str):
    """确保内置 driver 的 ctx 文件有 run/sys 头；返回 (records, epoch)。"""
    if store is None or drv != "openai":
        return [], 1
    slot = ctx.slot_of(name)
    records, _warnings = ctx.load_run(store.dir, slot)
    sys_text = relay.role_guard(name) + "\n\n" + relay.auto_guard()
    add = []
    if not records:
        bind = load_bind(store.dir)
        layers = [{"lane": x.get("lane"), "driver": x.get("driver")}
                  for x in bind.get("lanes", [])]
        s = upstream.settings()
        add.append(ctx.make_run(
            run_id=store.run_id, lane=name, layers=layers,
            created_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            model=upstream.lane_model(name), key_env=s.get("api_key_env") or "",
            upstream=s.get("base_url") or "openai"))
    if not any(r.get("t") == "sys" for r in records):
        add.append(ctx.make_sys(
            epoch=ctx.next_epoch(records), text=sys_text,
            at=time.strftime("%Y-%m-%dT%H:%M:%S")))
    if add:
        try:
            ctx.append_ctx(store.dir, slot, add)
            records = list(records) + add
        except Exception:
            pass
    epoch = 1
    for r in records:
        if r.get("t") == "sys":
            try:
                epoch = int(r.get("epoch") or 1)
            except (TypeError, ValueError):
                epoch = 1
    return records, epoch


def _ctx_origin_for(store, name: str) -> str:
    """本轮输入是谁说的：上一条已落盘回合是 host → host，对端 → peer，自己 → self。"""
    if store is None:
        return "host"
    try:
        turns = RunStore.load_turns(store.root, store.run_id)
    except Exception:
        turns = []
    if not turns:
        return "host"
    last = str(turns[-1].get("agent") or "")
    if last == name:
        return "self"
    if last in LANE_NAMES:
        return "peer"
    return "host"


def _ctx_append_turn(store, name: str, turn, text: str, origin: str,
                     drv: str, quiet: bool, records, epoch: int,
                     include_user: bool = True):
    """与 turn 同一次落盘写 ctx：用户原文一条；成功轮再写 assistant（失败轮无）。"""
    if quiet or store is None or drv != "openai":
        return
    slot = ctx.slot_of(name)
    base = list(records or [])
    rid = str(getattr(turn, "id", "") or "")
    recs = []
    if include_user:
        # user 行不挂失败轮的 turn_id：A28 要求失败轮 id 在 ctx 中无对应 msg；
        # §4.3 样例里 host/插话消息的 turn_id 也是空。
        recs.append(ctx.make_msg(
            id=ctx.next_msg_id(base), epoch=epoch, content=str(text or ""),
            role="user", origin=origin if origin in ctx.ORIGINS else "host",
            turn_id="", at=getattr(turn, "started_at", "") or ""))
    if turn.status == "ok" and (turn.output or "").strip():
        recs.append(ctx.make_msg(
            id=ctx.next_msg_id(base + recs), epoch=epoch,
            content=turn.output, role="assistant", origin="self",
            turn_id=rid, at=getattr(turn, "ended_at", "") or "",
            status="ok", finish_reason=getattr(turn, "finish_reason", "") or "",
            usage=getattr(turn, "usage", None)))
    try:
        ctx.append_ctx(store.dir, slot, recs)
    except Exception:
        pass


def _retry_delay(layer: str, kind: str, attempt: int) -> float:
    """重试退避秒数（SPEC §5.3）：rate_limit 1/2/4s，其余重试 1s。"""
    if str(kind or "") == "rate_limit":
        return (1.0, 2.0, 4.0)[max(0, min(int(attempt or 0), 2))]
    return 1.0


FOLD_PROMPT_TEMPLATE = (
    "下面是同一场对话的前半部分。请用不超过 800 字，按「谁说了什么、结论是什么、\n"
    "还有哪些没定」三块重写。保留所有已定死的决定和数字，不要补充任何新内容。\n"
    "只输出摘要正文，不要加标题或前缀。\n\n"
)


def _fold_plan(records, trigger_chars=0):
    """按 §4.6 R3 选出这一段要折的消息（纯读记录，不改文件）。

    返回 {"start","end","records","view","diag","epoch"}；没有可折段返回 None。
    规则：当前 epoch；最早连续一段活动 msg；不跨 sys/已有 fold；
    保护最近 4 轮（每个 assistant 轮连同它前面的 user），以及末尾未获回答的消息。
    """
    view, diag = ctx.build_view(records)
    ids = list(diag.get("ids") or [])
    msg_by_id = {}
    for r in records or []:
        if isinstance(r, dict) and r.get("t") == "msg":
            msg_by_id[str(r.get("id") or "")] = r
    epoch = int(diag.get("epoch") or 1)
    # 找 assistant 轮（view 里 role=assistant 的 msg）
    assistant_pos = []
    for i, m in enumerate(view):
        mid = str(ids[i] if i < len(ids) else "")
        if (m.get("role") == "assistant" and mid in msg_by_id):
            assistant_pos.append(i)
    if len(assistant_pos) < 5:
        # 至多 4 轮时全部属于「最近 4 轮」，不能折
        return None
    cutoff = assistant_pos[-4]
    if cutoff > 0 and view[cutoff - 1].get("role") == "user":
        cutoff -= 1
    # 找 [0, cutoff) 里最早连续一段 activity msg
    cand = []
    started = False
    for i in range(cutoff):
        mid = str(ids[i] if i < len(ids) else "")
        is_msg = mid in msg_by_id
        if is_msg:
            if not started:
                started = True
                cand = [i]
            elif i == cand[-1] + 1:
                cand.append(i)
            else:
                break
        elif started:
            break
        # 未 started 时：跳过 sys / 已有的 fold 摘要（重复折叠时折下一段最早的原文）
    if not cand:
        return None
    total = sum(len(str(m.get("content") or "")) for m in view)
    try:
        trigger = int(trigger_chars or 0)
    except (TypeError, ValueError):
        trigger = 0
    if trigger <= 0:
        trigger = total
    target = trigger * 0.5
    remaining = total
    chosen = []
    for i in cand:
        chosen.append(i)
        remaining -= len(str(view[i].get("content") or ""))
        if remaining <= target:
            break
    if not chosen:
        return None
    start_id = str(ids[chosen[0]])
    end_id = str(ids[chosen[-1]])
    sel = [msg_by_id[str(ids[i])] for i in chosen]
    return {"start": start_id, "end": end_id, "records": sel,
            "view": view, "diag": diag, "epoch": epoch,
            "remaining_chars": remaining, "total_chars": total,
            "trigger_chars": trigger}


def _fold_prompt(sel_records):
    body = ctx.view_text([
        {"role": r.get("role", "user"), "content": r.get("content", "")}
        for r in (sel_records or [])
    ])
    return FOLD_PROMPT_TEMPLATE + body


def _unfold_action(payload, root=None):
    """POST /api/unfold（或 /api/fold/unfold）：写一条 unfold 记录，不改原文。"""
    root = root or ROOT
    if not isinstance(payload, dict):
        payload = {}
    rid = str(payload.get("run_id") or "").strip()
    if not rid or rid in (".", "..") or not _TURN_ID_RE.fullmatch(rid):
        return 400, {"ok": False, "error": "参数不对"}
    runs_root = os.path.realpath(os.path.join(root, "runs"))
    rdir = os.path.realpath(os.path.join(runs_root, rid))
    if os.path.dirname(rdir) != runs_root or not os.path.isdir(rdir):
        return 404, {"ok": False, "error": "run 不存在"}
    bind = load_bind(rdir)
    lanes = {x.get("lane"): x for x in (bind.get("lanes") or [])}
    lane = str(payload.get("lane") or "").strip()
    if lane and lane not in LANE_NAMES:
        return 400, {"ok": False, "error": "参数不对"}
    if not lane:
        open_lanes = [n for n in LANE_NAMES
                      if (lanes.get(n) or {}).get("driver") == "openai"]
        if len(open_lanes) == 1:
            lane = open_lanes[0]
        elif len(open_lanes) > 1:
            return 400, {"ok": False, "error": "请指定 lane"}
        else:
            # 老档案 driver 可能缺省为 cdp；只有文件存在时退一步按文件找
            for n in LANE_NAMES:
                if os.path.exists(ctx.ctx_path(rdir, ctx.slot_of(n), legacy=True)):
                    lane = n
                    break
        if not lane:
            return 409, {"ok": False, "error": "这个 run 没有内置 driver 的 ctx"}
    slot = ctx.slot_of(lane)
    records, _warnings = ctx.load_run(rdir, slot)
    folds = [r for r in records if isinstance(r, dict) and r.get("t") == "fold"]
    active = {}
    for r in records:
        if not isinstance(r, dict):
            continue
        if r.get("t") == "fold":
            sup = r.get("supersedes")
            if sup:
                active.pop(str(sup), None)
            active[str(r.get("block") or "")] = r
        elif r.get("t") == "unfold":
            active.pop(str(r.get("block") or ""), None)
    block = str(payload.get("block") or "").strip()
    if not block:
        if not active:
            return 404, {"ok": False, "error": "没有可展开的折叠"}
        block = str(list(active.keys())[-1])
    elif not any(str(r.get("block")) == block for r in folds):
        return 404, {"ok": False, "error": "折叠块不存在"}
    elif block not in active:
        return 409, {"ok": False, "error": "这个折叠块已经展开过了"}
    rec = ctx.make_unfold(block=block,
                          reason=str(payload.get("reason") or "用户展开前文"))
    try:
        ctx.append_ctx(rdir, slot, [rec])
    except Exception as exc:
        return 500, {"ok": False, "error": str(exc)}
    with LOCK:
        if STATE.get("run_id") == rid:
            STATE["status"] = "已展开前文"
        rec_run = RUNS.get(rid)
        if rec_run is not None:
            rec_run["status"] = "已展开前文"
    try:
        new_records, _ = ctx.load_run(rdir, slot)
        view, diag = ctx.build_view(new_records)
        sha = ctx.view_sha256(view)
    except Exception:
        sha = ""
    return 200, {"ok": True, "action": "unfold", "run_id": rid,
                 "lane": lane, "block": block, "view_sha256": sha}


def _sleep_stoppable(seconds: float, stop) -> bool:
    """可被停止信号打断的等待；返回 True=等完，False=被停止。"""
    end = time.time() + max(0.0, float(seconds or 0))
    while time.time() < end:
        try:
            if stop and stop():
                return False
        except Exception:
            pass
        time.sleep(min(0.1, max(0.0, end - time.time())))
    return not (stop and stop())


def _pending_key(payload: dict) -> str:
    payload = payload or {}
    return str(payload.get("pending_key") or payload.get("run_id") or "")


def _mention_lane(interject) -> str:
    try:
        target, _ = relay.parse_mention(interject or "")
    except Exception:
        target = None
    return target if target in LANE_NAMES else ""


def _bridge_prompt(lane: str, boss_note: str = "") -> str:
    """私聊转讨论：让刚私聊完的模型先向对方做一轮问题描述。"""
    peer = relay.PERSONA_NAME.get(relay.other(lane), relay.other(lane))
    note = (boss_note or "").strip()
    head = f"老板刚刚说：{note}\n\n" if note else ""
    return (
        head
        + f"〔交接说明：刚才的私聊只有你和老板参与，{peer}没有看到。"
        f"请先向{peer}完整说明这次要讨论的问题：背景、目标、约束、"
        "你已经得出的结论，以及希望对方一起讨论或解决什么。"
        "只写这段说明，不要向老板提问，不要替对方发言。〕"
    )


def _pending_for(rid: str) -> int:
    """主线的 pending = 普通 next + 各 lane 的定向 next。调用方需持有 LOCK。"""
    if not rid:
        return 0
    return sum(v for k, v in PENDING.items()
               if k == rid or k.startswith(rid + "|"))


def _payload_lane(payload: dict) -> str:
    payload = payload or {}
    lane = str(payload.get("pending_lane") or "")
    if lane in LANE_NAMES:
        return lane
    return _mention_lane(payload.get("interject"))


def _pending_inc_locked(payload: dict):
    """调用方必须已持有 LOCK：与入队同一临界区。"""
    key = _pending_key(payload)
    if not key:
        return
    PENDING[key] = PENDING.get(key, 0) + 1
    lane = _payload_lane(payload)
    if lane:
        PENDING_LANES[(key, lane)] = PENDING_LANES.get((key, lane), 0) + 1


def _pending_dec_locked(payload: dict):
    """调用方必须已持有 LOCK：与出队同一临界区。"""
    key = _pending_key(payload)
    if not key:
        return
    PENDING[key] = max(0, PENDING.get(key, 1) - 1)
    lane = _payload_lane(payload)
    if lane:
        k = (key, lane)
        PENDING_LANES[k] = max(0, PENDING_LANES.get(k, 0) - 1)


def _queue_next(payload: dict):
    """自动接力等内部 next：入队与 PENDING 同一临界区。"""
    if not FORK:
        CMD.put(("next", payload))
        return
    payload.setdefault("pending_key", payload.get("run_id") or "")
    with LOCK:
        _pending_inc_locked(payload)
        QUEUES["control"].append(("next", payload))
        QCOND.notify_all()


def _q_push(name: str, item):
    with LOCK:
        QUEUES[name].append(item)
        QCOND.notify_all()


def _q_take(name: str):
    """从队列取一条；PENDING 由执行方在该指令结束时释放。"""
    with QCOND:
        while not QUEUES[name]:
            QCOND.wait()
        return QUEUES[name].pop(0)


def _q_size(name: str | None = None) -> int:
    with LOCK:
        if name is not None:
            return len(QUEUES.get(name) or [])
        return sum(len(q) for q in QUEUES.values())


def _lane_queue_has_ask_locked(lane: str) -> bool:
    busy_kinds = ("ask", "fork_lane", "recover", "resend", "fold")
    return any(k in busy_kinds for k, _ in (QUEUES.get(lane) or []))


def _harness_busy(lane: str) -> bool:
    """W4.5：该 harness 上任一 run 在跑、有补抓或已有排队任务都不许切会话。"""
    if not FORK:
        return False
    with LOCK:
        if LANE_OCCUPY.get(lane, 0) > 0 or LANE_PATCH.get(lane, 0) > 0:
            return True
        if _lane_queue_has_ask_locked(lane):
            return True
        for rec in RUNS.values():
            lane_rec = (rec.get("lanes") or {}).get(lane)
            if lane_rec and lane_rec.get("busy"):
                return True
        return False


def _drain_locked(run_id: str | None = None):
    global CREATE_ACTIVE
    for name in QUEUES:
        keep = []
        for kind, payload in QUEUES[name]:
            if kind in PASSIVE_QUEUE_KINDS:
                keep.append((kind, payload))
                continue
            if kind in ("start", "session_new"):
                CREATE_ACTIVE = False
            if kind == "next":
                key = _pending_key(payload)
                if run_id is None or key == run_id or key.startswith(run_id + "|"):
                    _pending_dec_locked(payload)
                    continue
            pr = payload.get("run_id") if isinstance(payload, dict) else ""
            drop = (run_id is None) or (pr == run_id)
            if drop:
                if (kind in ("ask", "fork_lane") and isinstance(payload, dict)
                        and payload.get("active")):
                    _release_run_active_locked(pr)
                if isinstance(payload, dict) and payload.get("pending_key"):
                    _pending_dec_locked(payload)
                continue
            keep.append((kind, payload))
        QUEUES[name][:] = keep


def _any_lane_busy_locked() -> bool:
    """调用方必须持有 LOCK：任一 lane 正在驱动 harness 或已有 run 标记忙。"""
    if any(LANE_OCCUPY.get(name, 0) > 0 for name in LANE_NAMES):
        return True
    if any(LANE_PATCH.get(name, 0) > 0 for name in LANE_NAMES):
        return True
    for rec in RUNS.values():
        if rec.get("busy"):
            return True
        for lane in (rec.get("lanes") or {}).values():
            if lane.get("busy"):
                return True
    return False


def _any_queue_work_locked() -> bool:
    """调用方必须持有 LOCK：队列里是否有真正的生成/接力/结构指令（排除只读查询）。"""
    return any(kind not in PASSIVE_QUEUE_KINDS
               for qname in QUEUES for kind, _payload in QUEUES[qname])


def _authoritative_block(kind: str = "", payload=None) -> bool:
    """W4.6：两个权威入口（/api/start、/api/new）共用的并行守卫。

    FORK=1 且（任一 lane 忙 ∨ 任一队列非空）→ 返回 True，调用方回
    409 runs_active，本函数不做任何副作用。空闲时在同一 LOCK 临界区里
    清空队列/PENDING、解除 CANCEL，并把本次指令直接投进 control——
    判定与清空/入队不能拆开，否则“判完再被别处塞一条”仍会丢指令。
    PB_FORK=0 时恒 False，交给调用方走 v1 逻辑。
    """
    global CREATE_ACTIVE
    if not FORK:
        return False
    with LOCK:
        if CREATE_ACTIVE:
            # V1：创建尚未登记 RUNS 时也必须挡住其它权威入口
            return True
        if _any_lane_busy_locked() or _any_queue_work_locked():
            return True
        _drain_locked(None)
        PENDING.clear()
        PENDING_LANES.clear()
        if kind:
            if kind in ("start", "session_new"):
                CREATE_ACTIVE = True
            QUEUES["control"].append((kind, payload if payload is not None else {}))
            QCOND.notify_all()
    CANCEL.clear()
    return False


def _drain_queue(run_id: str | None = None):
    """缺省清空全部；带 run_id 时只丢这个 run 的指令，不动别的 run。"""
    if FORK:
        with LOCK:
            _drain_locked(run_id)
        return
    while not CMD.empty():
        try:
            CMD.get_nowait()
        except queue.Empty:
            break


def _drain_nonpassive_cmd():
    """非 FORK 的 CMD 队列：清掉真正的待执行指令，但保留只读查询（会话/模型列表）。"""
    keep = []
    while True:
        try:
            kind, payload = CMD.get_nowait()
        except queue.Empty:
            break
        if kind in PASSIVE_QUEUE_KINDS:
            keep.append((kind, payload))
    for item in keep:
        CMD.put(item)


def _reset_pending():
    with LOCK:
        PENDING.clear()
        PENDING_LANES.clear()


def _release_run_active_locked(rid: str):
    """调用方必须已持有 LOCK。"""
    if not rid:
        return
    RUN_ACTIVE[rid] = max(0, RUN_ACTIVE.get(rid, 1) - 1)
    RUN_IDLE.notify_all()


def _release_run_active(rid: str):
    """释放主线 ask 计数；control 的下一轮等它归零。"""
    if not rid:
        return
    with RUN_IDLE:
        _release_run_active_locked(rid)


def _lane_for(kind: str, payload) -> str:
    if kind == "bind":
        return payload if payload in LANE_NAMES else "doubao"
    if kind in ("sessions", "models"):
        return payload[0] if payload and payload[0] in LANE_NAMES else "doubao"
    if kind == "model":
        return payload[0] if payload and payload[0] in LANE_NAMES else "doubao"
    if kind == "doubao_mode":
        return "doubao"
    if isinstance(payload, dict):
        lane = payload.get("lane") or payload.get("target")
        if lane in LANE_NAMES:
            return lane
    return "doubao"


def _dispatch_loop():
    """单入口 CMD → control / 两条 lane 私有队列。仅 PB_FORK=1 时启动。"""
    while True:
        kind, payload = CMD.get()
        if kind == "next":
            target = "control"
        elif kind in LANE_KINDS:
            target = _lane_for(kind, payload)
        else:
            target = "control"
        _q_push(target, (kind, payload))


_TIMING_LOCK = threading.Lock()


def _write_lane_timing(lane: str, rid: str, take_ts: float, done_ts: float):
    """E7b 白盒证据：每条 lane 的 [take_ts, done_ts] 落到该 run 目录。"""
    if not rid:
        return
    try:
        line = json.dumps({
            "lane": lane, "run_id": rid,
            "take_ts": round(take_ts, 3), "done_ts": round(done_ts, 3),
        }, ensure_ascii=False)
        path = os.path.join(ROOT, "runs", rid, "lane-timing.jsonl")
        with _TIMING_LOCK:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception:
        pass


def _store_of(payload: dict):
    rid = payload.get("run_id") or ""
    return RunStore(ROOT, run_id=rid) if rid else None


def _run_lane_cmd(lane: str, kind: str, payload):
    if kind in ("ask", "fork_lane"):
        payload["_ask_started"] = True
        forward = payload.get("forward") or {}
        turn = CORE._ask_now(
            lane, payload.get("text") or "",
            direct=bool(payload.get("direct")),
            quiet=bool(payload.get("quiet")),
            store=_store_of(payload),
            timeout=int(payload.get("timeout") or 0),
            persist=bool(payload.get("persist", True)),
            active_counted=bool(payload.get("active")),
            bridge=bool(forward),
            resend=bool(payload.get("resend")),
        )
        if payload.get("box") is not None:
            payload["box"]["turn"] = turn
        # 私聊转讨论：上一棒的问题描述写完后，自动交给对方开始讨论
        peer = str(forward.get("lane") or "")
        if (peer in LANE_NAMES and turn is not None and turn.status == "ok"
                and (turn.output or "").strip()):
            run_store = _store_of(payload)
            if run_store is not None:
                CORE._enqueue_ask(peer, turn.output.strip(), store=run_store)
        return
    if kind == "session_check":
        # V1：创建前只读校验——ready + WB conversations.get(id)，不切会话
        box = payload["box"]
        try:
            drv = payload.get("driver") or CORE._driver_for_lane(lane)
            ad = CORE._ad(lane, drv)
            # 内置 driver 没有客户端会话要校验，直接放行（建会话时也不给它 session_id）
            if not getattr(ad, "has_sessions", True):
                box["ok"] = True
                box["why"] = "内置 driver，无客户端会话"
                box["exists"] = True
                return
            ok, why = ad.ready()
            box["ok"] = bool(ok)
            box["why"] = str(why or "")
            # 只读存在性校验按 driver 判：WorkBuddy 适配器有 session_exists，
            # 豆包桌面端适配器没有对应只读 API（保持原行为：创建时不校验）。
            check = getattr(ad, "session_exists", None)
            if ok and drv == "cdp:workbuddy" and callable(check):
                box["exists"] = bool(check(payload.get("sid") or ""))
            else:
                box["exists"] = True
        except Exception as e:
            box["ok"] = False
            box["why"] = str(e)
            box["exists"] = False
        return
    if kind == "rename":
        box = payload["box"]
        try:
            fn = getattr(CORE._ad(lane, CORE._driver_for_lane(lane)),
                         "rename_session", None)
            box["ok"] = bool(fn(payload.get("sid") or "", payload.get("title") or "")) if fn else False
        except Exception as e:
            box["ok"] = False
            box["why"] = str(e)
        return
    if kind == "drop_cdp_adapter":
        try:
            relay.drop_adapter(lane, "cdp:workbuddy")
        except Exception:
            pass
        return
    if kind == "switch_desktop":
        CORE.on_switch_desktop(payload)
        return
    if kind == "open":
        CORE.on_open(payload)
    elif kind == "bind":
        CORE.on_bind(payload)
    elif kind == "sessions":
        CORE.on_sessions(payload)
    elif kind == "models":
        CORE.on_models(payload)
    elif kind == "model":
        CORE.on_model(payload)
    elif kind == "doubao_mode":
        CORE.on_doubao_mode(payload)
    elif kind == "recover":
        CORE.on_recover(payload)
    elif kind == "resend":
        CORE.on_resend(payload)
    elif kind == "fold":
        CORE.on_fold(payload)
    else:
        CORE.set_status(f"未知 lane 指令：{kind}")


def _lane_loop(lane: str):
    while True:
        kind, payload = _q_take(lane)
        take_ts = time.time()
        busy = kind in ("ask", "fork_lane", "recover", "resend", "fold")
        if busy:
            with LOCK:
                LANE_OCCUPY[lane] = LANE_OCCUPY.get(lane, 0) + 1
        started = False
        try:
            _run_lane_cmd(lane, kind, payload)
            started = True
        except Exception as e:
            with LOCK:
                STATE["status"] = f"错误：{e}"
            box = payload.get("box") if isinstance(payload, dict) else None
            ev = payload.get("ev") if isinstance(payload, dict) else None
            if box is not None:
                box["error"] = str(e)
            if ev is not None:
                ev.set()
            if (not started and isinstance(payload, dict) and payload.get("active")
                    and not payload.get("_ask_started")):
                _release_run_active(payload.get("run_id"))
        finally:
            done_ts = time.time()
            if busy:
                with LOCK:
                    LANE_OCCUPY[lane] = max(0, LANE_OCCUPY.get(lane, 0) - 1)
            if (kind in ("ask", "fork_lane") and isinstance(payload, dict)
                    and payload.get("timing", True)):
                _write_lane_timing(lane, payload.get("run_id") or "", take_ts, done_ts)
            if isinstance(payload, dict) and payload.get("pending_key"):
                with LOCK:
                    _pending_dec_locked(payload)
            # 同步等待的指令：正常结束也要唤醒调用方
            ev = payload.get("ev") if isinstance(payload, dict) else None
            if ev is not None:
                ev.set()


def _run_control_cmd(kind: str, payload):
    if kind == "next":
        ok = CORE.on_next(payload.get("interject", ""), payload.get("bind") or {},
                          payload.get("role") or "boss",
                          run_id=payload.get("run_id") or "",
                          pending_key=payload.get("pending_key") or "",
                          broadcast_id=payload.get("broadcast_id") or "",
                          auto=bool(payload.get("auto")))
        if not ok and payload.get("pending_key"):
            with LOCK:
                _pending_dec_locked(payload)
    elif kind == "start":
        CORE.on_start(payload.get("topic", ""), payload.get("bind"),
                      payload.get("role") or "boss")
    elif kind == "host":
        CORE.on_host(payload.get("text", ""), payload.get("agent") or "host")
    elif kind == "new":
        CORE.on_new()
    elif kind == "session_new":
        CORE.on_session_new(payload)
    elif kind == "fork":
        CORE.on_fork(payload)
    elif kind == "merge":
        CORE.on_merge(payload)
    elif kind == "fork_cancel":
        CORE.on_fork_cancel(payload)
    elif kind == "conclude":
        CORE.on_conclude(payload)
    elif kind == "noop":
        CORE.set_status("已停止")
    else:
        CORE.set_status(f"未知指令：{kind}")


def _control_loop():
    while True:
        kind, payload = _q_take("control")
        with LOCK:
            STATE["worker_cmd"] = kind
            STATE["worker_since"] = time.time()
        try:
            _run_control_cmd(kind, payload)
        except Exception as e:
            CORE.set_status(f"错误：{e}")
        finally:
            with LOCK:
                STATE["worker_cmd"] = ""
                STATE["worker_since"] = None


def _public_runs() -> list:
    """§6.1 的 runs[]：当前主线 + 它的分叉子 run。

    只投影当前拓扑：别的会话、私聊、已合并的老分叉子项都不混进来，
    否则前端按 lane 找子 run 时会认错对象。
    """
    if not FORK:
        return []
    with LOCK:
        active = STATE.get("run_id") or ""
        snaps = [(rid, rec["kind"], rec["state"], bool(rec["busy"]),
                  rec.get("parent_id"),
                  {name: (bool(lane.get("busy")), int(lane.get("pending", 0)))
                   for name, lane in rec["lanes"].items()},
                  rec.get("busy_agent"), rec.get("busy_since"),
                  rec.get("progress"), rec.get("fail_hint"))
                 for rid, rec in RUNS.items()]
    rows = []
    pending_approval = None
    try:
        pending_approval = _pending_tool_approval()
    except Exception:
        pending_approval = None
    for (rid, kind, state, busy, parent_id, lane_state,
         busy_agent, busy_since, progress, fail_hint) in snaps:
        if not active:
            continue
        if rid != active and (kind != "direct" or parent_id != active
                              or state == "merged"):
            continue
        bind = load_bind(os.path.join(ROOT, "runs", rid))
        info = {x["lane"]: x for x in bind["lanes"]}
        names = [x["lane"] for x in bind["lanes"]] or list(lane_state)
        rows.append({
            "run_id": rid,
            "kind": kind,
            "state": state,
            "busy": busy,
            "busy_agent": busy_agent,
            "busy_since": busy_since,
            "progress": progress,
            "fail_hint": fail_hint,
            "pending_tool_approval": (pending_approval
                                      if (pending_approval or {}).get("run_id") == rid
                                      else None),
            "lanes": [{
                "lane": name,
                "busy": lane_state.get(name, (False, 0))[0],
                "pending": lane_state.get(name, (False, 0))[1],
                "session_id": (info.get(name) or {}).get("session_id", ""),
                "title": (info.get(name) or {}).get("title", ""),
                "driver": (info.get(name) or {}).get("driver", ""),
            } for name in names],
        })
    return rows


def _usage_summary(turns) -> dict:
    """§5.4：有 token usage 的轮数 / 总轮数分开统计；缺 usage 的轮记 unknown，绝不当 0。"""
    zero = lambda: {"total": 0, "with_usage": 0, "unknown": 0,
                    "prompt_tokens": 0, "completion_tokens": 0,
                    "total_tokens": 0, "prompt_chars": 0}
    out = zero()
    out["lanes"] = {n: zero() for n in LANE_NAMES}
    for t in turns or []:
        if not isinstance(t, dict):
            continue
        ag = t.get("agent")
        if ag not in LANE_NAMES:
            continue
        for bucket in (out, out["lanes"][ag]):
            bucket["total"] += 1
        u = t.get("usage")
        has_tokens = False
        if isinstance(u, dict):
            for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
                v = u.get(k)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    has_tokens = True
                    for bucket in (out, out["lanes"][ag]):
                        bucket[k] += int(v)
            pc = u.get("prompt_chars")
            if isinstance(pc, (int, float)) and not isinstance(pc, bool):
                for bucket in (out, out["lanes"][ag]):
                    bucket["prompt_chars"] += int(pc)
        for bucket in (out, out["lanes"][ag]):
            if has_tokens:
                bucket["with_usage"] += 1
            else:
                bucket["unknown"] += 1
    return out


def _run_fold_info(rid: str):
    """返回 (has_openai_lane, active_folds)；只读 ctx。"""
    rdir = os.path.join(ROOT, "runs", rid)
    try:
        bind = load_bind(rdir)
    except Exception:
        return False, []
    has_openai = False
    folds = []
    for item in bind.get("lanes") or []:
        if item.get("driver") != "openai":
            continue
        has_openai = True
        lane = item.get("lane")
        if lane not in LANE_NAMES:
            continue
        try:
            records, _ = ctx.load_run(rdir, ctx.slot_of(lane))
        except Exception:
            records = []
        active = {}
        for r in records:
            if not isinstance(r, dict):
                continue
            if r.get("t") == "fold":
                sup = r.get("supersedes")
                if sup:
                    active.pop(str(sup), None)
                active[str(r.get("block") or "")] = r
            elif r.get("t") == "unfold":
                active.pop(str(r.get("block") or ""), None)
        for block, r in active.items():
            if not block:
                continue
            folds.append({
                "block": block, "lane": lane,
                "range": r.get("range") or [],
                "at": r.get("at") or "",
                "summary": str(r.get("summary") or "")[:240],
            })
    return has_openai, folds


def _dir_bytes(path: str) -> int:
    total = 0
    try:
        for base, dirs, files in os.walk(path):
            for fn in files:
                try:
                    total += os.path.getsize(os.path.join(base, fn))
                except OSError:
                    pass
    except Exception:
        pass
    return total


def _parse_iso_seconds(value) -> float:
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        from datetime import datetime
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return float(dt.timestamp())
    except Exception:
        return 0.0


def _run_gc_row(rdir: str, rid: str, protect_days: int = None) -> dict:
    if protect_days is None:
        try:
            protect_days = int(config.RUNS_PROTECT_DAYS)
        except Exception:
            protect_days = 7
    meta = RunMeta.load(rdir, rid)
    try:
        bind = load_bind(rdir)
    except Exception:
        bind = {"topic": "", "ts": 0}
    ts = 0.0
    for v in (meta.updated_at, meta.created_at, bind.get("at")):
        ts = max(ts, _parse_iso_seconds(v))
    try:
        if isinstance(bind.get("ts"), (int, float)):
            ts = max(ts, float(bind["ts"]))
    except Exception:
        pass
    if ts <= 0:
        try:
            ts = os.path.getmtime(rdir)
        except OSError:
            ts = time.time()
    age_days = max(0.0, (time.time() - ts) / 86400.0)
    state = str(meta.state or "running")
    protected = bool(state in ("merged", "frozen", "disputed")
                     or age_days < float(protect_days))
    try:
        title = RunStore._title_for(
            {"topic": meta.topic or bind.get("topic") or ""}, rdir, rid)
    except Exception:
        title = meta.topic or bind.get("topic") or rid
    return {
        "run_id": rid, "title": title, "at": bind.get("at") or "",
        "ts": ts, "state": state, "bytes": _dir_bytes(rdir),
        "age_days": round(age_days, 2), "protected": protected,
    }


def _cfg_int(name: str, default: int) -> int:
    v = getattr(config, name, default)
    if v in (None, ""):
        return int(default)
    try:
        return int(v)
    except (TypeError, ValueError):
        return int(default)


def _runs_stats(root: str = None) -> dict:
    root = root or ROOT
    runs_dir = os.path.join(root, "runs")
    keep_days = _cfg_int("RUNS_KEEP_DAYS", 90)
    keep_gb = _cfg_int("RUNS_KEEP_GB", 2)
    protect_days = _cfg_int("RUNS_PROTECT_DAYS", 7)
    rows = []
    try:
        if os.path.isdir(runs_dir):
            for name in sorted(os.listdir(runs_dir)):
                d = os.path.join(runs_dir, name)
                if os.path.isdir(d) and not name.startswith("_"):
                    rows.append(_run_gc_row(d, name, protect_days))
    except Exception:
        rows = []
    total_bytes = sum(r["bytes"] for r in rows)
    clean = [r for r in rows if not r["protected"]]
    clean_bytes = sum(r["bytes"] for r in clean)
    over_size = clean_bytes > keep_gb * (1024 ** 3)
    over_age = any(r["age_days"] > keep_days for r in clean)
    over_reason = "size" if over_size else ("age" if over_age else "")
    return {
        "ok": True, "runs": len(rows), "bytes": total_bytes,
        "keep_days": keep_days, "keep_gb": keep_gb,
        "over": bool(over_size or over_age), "over_reason": over_reason,
        "protect_days": protect_days,
        "clean_runs": len(clean), "clean_bytes": clean_bytes,
    }


def _runs_candidates(root: str = None) -> dict:
    root = root or ROOT
    runs_dir = os.path.join(root, "runs")
    protect_days = _cfg_int("RUNS_PROTECT_DAYS", 7)
    items = []
    try:
        if os.path.isdir(runs_dir):
            for name in sorted(os.listdir(runs_dir), reverse=True):
                d = os.path.join(runs_dir, name)
                if not os.path.isdir(d) or name.startswith("_"):
                    continue
                row = _run_gc_row(d, name, protect_days)
                if not row["protected"]:
                    items.append({k: row[k] for k in (
                        "run_id", "title", "at", "bytes", "state", "age_days")})
    except Exception:
        items = []
    return {"ok": True, "runs": items,
            "keep_days": _cfg_int("RUNS_KEEP_DAYS", 90),
            "keep_gb": _cfg_int("RUNS_KEEP_GB", 2),
            "protect_days": protect_days}


def _runs_gc(payload, role: str = "boss", root: str = None):
    """POST /api/runs/gc：只删用户点名的 run_id 列表，写审计 runs/_gc.log。"""
    root = root or ROOT
    if not isinstance(payload, dict):
        payload = {}
    ids = payload.get("run_ids")
    if ids is None:
        ids = payload.get("ids")
    if not isinstance(ids, list) or not ids:
        return 400, {"ok": False, "error": "必须提供要清理的 run_ids 列表"}
    runs_root = os.path.realpath(os.path.join(root, "runs"))
    rows = []
    seen = set()
    for raw in ids:
        rid = str(raw or "").strip()
        if (not rid or rid in (".", "..") or not _TURN_ID_RE.fullmatch(rid)
                or rid in seen):
            return 400, {"ok": False, "error": "参数不对"}
        seen.add(rid)
        rdir = os.path.realpath(os.path.join(runs_root, rid))
        if os.path.dirname(rdir) != runs_root or not os.path.isdir(rdir):
            return 404, {"ok": False, "error": f"run 不存在：{rid}"}
        row = _run_gc_row(rdir, rid)
        if row["protected"]:
            return 409, {"ok": False, "error": f"run 受保护，不可清理：{rid}"}
        why = _delete_block_reason(rid)
        if why:
            return 409, {"ok": False, "error": why}
        rows.append(row)
    deleted = []
    with DELETE_LOCK:
        for row in rows:
            rid = row["run_id"]
            try:
                removed = _delete_run_tree(rid)
            except Exception as exc:
                return 500, {"ok": False, "error": str(exc),
                             "deleted": deleted}
            entry = {"who": role or "boss",
                     "when": time.strftime("%Y-%m-%dT%H:%M:%S"),
                     "run_id": rid, "bytes": row["bytes"],
                     "removed": removed}
            try:
                os.makedirs(runs_root, exist_ok=True)
                with open(os.path.join(runs_root, "_gc.log"), "a",
                          encoding="utf-8") as f:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            except Exception:
                pass
            deleted.append({"run_id": rid, "bytes": row["bytes"],
                            "removed": removed})
    return 200, {"ok": True, "deleted": deleted,
                 "freed_bytes": sum(x["bytes"] for x in deleted)}


def _sync_drivers(data: dict, run_id: str = ""):
    """§3.4/§3.5：/api/state 只在「某槽 driver 与位置默认不同」时带 drivers。

    两槽都是位置默认值时整个键不出现——没做过任何配置的表现才与 v1.0.3 一致（A1）。
    """
    lanes = {}
    if run_id:
        try:
            bind = load_bind(os.path.join(ROOT, "runs", run_id))
            for item in bind["lanes"]:
                lanes[item["lane"]] = item["driver"]
        except Exception:
            lanes = {}
    if not lanes:
        lanes = dict(DRIVER_DEFAULT)
    diff = {lane: drv for lane, drv in lanes.items()
            if drv != DRIVER_DEFAULT.get(lane, "")}
    if diff:
        # 只要有任一槽不是位置默认，就带完整两槽（A19 断言两槽都在）
        data["drivers"] = {lane: lanes.get(lane) or DRIVER_DEFAULT.get(lane, "")
                           for lane in ("doubao", "workbuddy")}
    else:
        data.pop("drivers", None)
    return data


def _gateway_v1_url() -> str:
    try:
        return f"http://127.0.0.1:{gateway.port()}/v1".rstrip("/")
    except Exception:
        return ""


def _third_party_model_configured() -> bool:
    """是否显式配置了内置网关以外的第三方模型上游（base_url 非空且不是本机网关）。"""
    try:
        base = str(getattr(config, "BUILTIN_BASE_URL", "") or "").strip().rstrip("/")
    except Exception:
        base = ""
    if not base:
        return False
    return base != _gateway_v1_url()


def _write_bind_lane_gateway(rdir: str) -> bool:
    """把 run 的 workbuddy 槽改回内置模型（openai）通道，保留原桌面会话 id 以便再切回。"""
    path = os.path.join(rdir, "bind.json")
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raw = {}
    except Exception:
        raw = {}
    lanes = raw.get("lanes")
    if not isinstance(lanes, list):
        lanes = bind_lanes(raw)
    hit = False
    out = []
    for item in lanes:
        if not isinstance(item, dict):
            continue
        it = dict(item)
        if str(it.get("lane") or "") == "workbuddy":
            hit = True
            it["driver"] = "openai"
        out.append(it)
    if not hit:
        out.append({"lane": "workbuddy", "driver": "openai",
                    "session_id": "", "title": ""})
    raw["lanes"] = out
    if "topic" not in raw:
        raw["topic"] = ""
    if "at" not in raw:
        raw["at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    if "broadcast_shared" not in raw:
        raw["broadcast_shared"] = []
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return True
    except Exception:
        try:
            os.remove(tmp)
        except Exception:
            pass
        return False


def _switch_workbuddy_to_gateway(rid: str = "") -> dict:
    """开启内置网关后把小陈从本地 WorkBuddy 桌面端切回网关（openai）连接。"""
    rid = str(rid or "").strip()
    if not rid:
        with LOCK:
            rid = str(STATE.get("run_id") or "")
    if not rid:
        return {"changed": False}
    rdir = os.path.join(ROOT, "runs", rid)
    if not os.path.isdir(rdir):
        return {"changed": False}
    try:
        bind = load_bind(rdir)
        wb = next((x for x in bind.get("lanes", []) if x.get("lane") == "workbuddy"), {})
        if str(wb.get("driver") or "") == "openai":
            return {"changed": False, "driver": "openai"}
        if not _write_bind_lane_gateway(rdir):
            return {"changed": False, "error": "写入 bind.json 失败"}
    except Exception as e:
        return {"changed": False, "error": str(e)}
    msg = "内置网关已开启，小陈已切回网关连接"
    try:
        cur_model = upstream.lane_model("workbuddy")
    except Exception:
        cur_model = ""
    with LOCK:
        STATE["bound"]["workbuddy"] = {"ok": True, "why": "内置 driver，无客户端会话",
                                       "id": "", "builtin": True}
        MODEL_CACHE.pop("workbuddy", None)
        STATE["models"]["workbuddy"] = cur_model
        STATE["model_drivers"]["workbuddy"] = "openai"
        if STATE.get("run_id") == rid:
            STATE["fail_hint"] = None
            STATE["status"] = msg
        rec = RUNS.get(rid)
        if rec is not None:
            rec["fail_hint"] = None
            rec["status"] = msg
    _sync_active()
    if FORK:
        _q_push("workbuddy", ("drop_cdp_adapter", {"lane": "workbuddy"}))
    return {"changed": True, "driver": "openai", "status": msg}


def _lane_drivers_snapshot() -> dict:
    """当前会话每个槽位实际生效的 driver（cdp:doubao / cdp:workbuddy / openai）。"""
    with LOCK:
        rid = str(STATE.get("run_id") or "")
    bound = {}
    if rid:
        try:
            rdir = os.path.join(ROOT, "runs", rid)
            if os.path.isdir(rdir):
                for it in load_bind(rdir).get("lanes", []):
                    bound[it.get("lane")] = it.get("driver") or ""
        except Exception:
            pass
    out = {}
    for lane in LANE_NAMES:
        drv = bound.get(lane) or ""
        if not drv:
            try:
                drv = driver_for(lane)
            except Exception:
                drv = ""
        out[lane] = drv
    return out


def _models_cache_get(target: str, drv_now: str):
    """取某槽位的模型列表缓存；只认同一个 driver 的缓存，driver 不符返回 None。"""
    with LOCK:
        c = MODEL_CACHE.get(target)
        if not (c and c.get("items") and c.get("driver") == drv_now
                and time.time() - c.get("at", 0) < MODEL_TTL):
            return None
        if drv_now == "openai":
            cur = upstream.lane_model(target)
        else:
            cur = str(c.get("current") or STATE["models"].get(target, "") or "")
        return {"ok": True, "current": cur, "driver": drv_now,
                "items": c["items"], "cached": True,
                "labels": (c.get("labels") or {}) if drv_now == "openai" else {},
                "configured": bool(c.get("configured")) if drv_now == "openai" else False}


def _lane_channels_snapshot(gw=None) -> dict:
    """顶部栏用：两个角色当前各走什么模型通道（只给中文可读标签）。"""
    try:
        g = gw if isinstance(gw, dict) else gateway.status()
    except Exception:
        g = {}
    try:
        third = _third_party_model_configured()
    except Exception:
        third = False
    with LOCK:
        rid = str(STATE.get("run_id") or "")
        doubao_ch = str(STATE.get("doubao_channel") or "")
    drivers = {}
    if rid:
        try:
            rdir = os.path.join(ROOT, "runs", rid)
            if os.path.isdir(rdir):
                for it in load_bind(rdir).get("lanes", []):
                    drivers[it.get("lane")] = it.get("driver") or ""
        except Exception:
            pass
    out = {}
    for lane in LANE_NAMES:
        drv = drivers.get(lane) or ""
        if not drv:
            try:
                drv = driver_for(lane)
            except Exception:
                drv = ""
        if drv == "openai":
            if third:
                label = "第三方模型"
            elif g.get("running"):
                label = "内置网关"
            else:
                label = "内置模型（未就绪）"
        elif drv == "cdp:doubao":
            label = "豆包桌面端"
            if doubao_ch and ("未就绪" in doubao_ch or "启动中" in doubao_ch):
                label = doubao_ch
        elif drv == "cdp:workbuddy":
            label = "WorkBuddy 桌面端"
        else:
            label = lane
        out[lane] = label
    return out


def _right_idle_snapshot(gw=None) -> dict:
    """右槽（小陈）是否空载：网关没在跑、也没配第三方模型，且该槽仍绑着 openai。"""
    try:
        g = gw if isinstance(gw, dict) else gateway.status()
    except Exception:
        g = {}
    with LOCK:
        rid = str(STATE.get("run_id") or "")
    drv = ""
    if rid:
        try:
            rdir = os.path.join(ROOT, "runs", rid)
            if os.path.isdir(rdir):
                drv = lane_driver("workbuddy", load_bind(rdir))
        except Exception:
            drv = ""
    if not drv:
        try:
            drv = driver_for("workbuddy")
        except Exception:
            drv = ""
    third = _third_party_model_configured()
    running = bool(g.get("running"))
    idle = (drv == "openai") and (not running) and (not third)
    return {
        "idle": idle,
        "driver": drv,
        "gateway_running": running,
        "gateway_enabled": bool(g.get("enabled")),
        "third_party": third,
    }


def _write_bind_lane_desktop(rdir: str, sid: str, title: str = "") -> bool:
    """把 run 的 workbuddy 槽改绑到 cdp:workbuddy（只改这一个槽，其余字段保留）。"""
    path = os.path.join(rdir, "bind.json")
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raw = {}
    except Exception:
        raw = {}
    lanes = raw.get("lanes")
    if not isinstance(lanes, list):
        lanes = bind_lanes(raw)
    hit = False
    out = []
    for item in lanes:
        if not isinstance(item, dict):
            continue
        it = dict(item)
        if str(it.get("lane") or "") == "workbuddy":
            hit = True
            it["driver"] = "cdp:workbuddy"
            it["session_id"] = str(sid or "")
            if title:
                it["title"] = str(title)
        out.append(it)
    if not hit:
        out.append({"lane": "workbuddy", "driver": "cdp:workbuddy",
                    "session_id": str(sid or ""), "title": str(title or "")})
    raw["lanes"] = out
    if "topic" not in raw:
        raw["topic"] = ""
    if "at" not in raw:
        raw["at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    if "broadcast_shared" not in raw:
        raw["broadcast_shared"] = []
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return True
    except Exception:
        try:
            os.remove(tmp)
        except Exception:
            pass
        return False


def _session_busy_locked(sid: str, lane: str | None = None) -> str:
    """V1：会话硬独占。merged 不算占用；返回占用它的 run_id，空闲返回空串。

    占用按客户端会话本身算，不按槽位名：跨槽选 driver 后，同一客户端会话
    （例如 WorkBuddy 的某条会话）可能在左槽被选中、却在右槽的 run 里被占用，
    仍必须判忙。lane 参数仅为兼容旧调用保留，不再用于跳过其它槽位。
    """
    sid = str(sid or "").strip()
    if not sid:
        return ""
    for rid, rec in RUNS.items():
        # disputed 仅为旧数据兼容（V2 新写入不产生这种状态）
        if rec.get("state") not in ("running", "frozen", "disputed"):
            continue
        for item in load_bind(os.path.join(ROOT, "runs", rid))["lanes"]:
            if str(item.get("session_id") or "").strip() == sid:
                return rid
    return ""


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


def _direct_children(run_id: str) -> list:
    """扫 runs/ 找 parent_id 指向该 run 的全部 direct 子 run（不受列表 40 条上限影响）。"""
    base = os.path.join(ROOT, "runs")
    out = []
    if not os.path.isdir(base):
        return out
    for name in os.listdir(base):
        if name == run_id:
            continue
        d = os.path.join(base, name)
        if not os.path.isdir(d):
            continue
        meta = RunMeta.load(d, name)
        if meta.kind == "direct" and meta.parent_id == run_id:
            out.append(name)
    return out


def _run_work_locked(run_id: str) -> bool:
    """这条 run 自己还有没有会写回 STATE 的工作（调用方必须持有 LOCK）。

    只认它自己的在跑/排队：别的 run 的私聊、连接检测、列会话都不算。
    以前用“任一 lane 忙 / 任一队列非空”一刀切，导致启动刷新期间点记录
    被静默拒绝——界面显示 A，服务端其实还在 B，随后前端又把客户端拉回 B。
    """
    if not run_id:
        return False
    if (STATE.get("run_id") or "") == run_id and (
            STATE.get("busy") or STATE.get("stopping")):
        return True
    if RUN_ACTIVE.get(run_id, 0) > 0:
        return True
    if any(v > 0 for k, v in PENDING.items()
           if k == run_id or k.startswith(run_id + "|")):
        return True
    if any(v > 0 for (k, _lane), v in PENDING_LANES.items()
           if k == run_id or k.startswith(run_id + "|")):
        return True
    for name in LANE_NAMES:
        for kind, payload in (QUEUES.get(name) or []):
            if kind != "ask" or not isinstance(payload, dict):
                continue
            if str(payload.get("run_id") or "") == run_id:
                return True
    return False


def _restore_active_run(run_id: str, allow_switch: bool = False) -> bool:
    """把已有 discuss run 恢复为当前主线（重启后打开会话、点回分支时用）。

    返回 False 表示后台还有任务、或当前主线不允许切走；调用方只按历史记录查看，
    不能为了“看一眼旧记录”把正在跑的 run 顶掉。
    """
    rdir = os.path.join(ROOT, "runs", run_id)
    meta = RunMeta.load(rdir, run_id)
    store = RunStore(ROOT, run_id=run_id)
    if meta.state in ("frozen", "disputed"):
        # 分支中：STATE 只装分叉点之前的主线回合，两侧子 run 由分支视图单独投影
        turns = RunStore.load_turns(ROOT, run_id)
    else:
        # 含合并记录的主线要连总结一起恢复，否则重启后总结会消失
        turns = RunStore.load_merged_view(ROOT, run_id)["turns"]
    speaker, last_output = "workbuddy", ""
    for t in reversed(turns):
        if t.get("agent") in LANE_NAMES and t.get("status") == "ok":
            speaker = relay.other(t["agent"])
            last_output = t.get("output") or ""
            break
    _sync_active()      # 先把旧主线的内存状态落回 RUNS，再切
    with LOCK:
        active = STATE.get("run_id") or ""
        if active and active != run_id and not allow_switch:
            return False
        # 创建/控制指令正在跑时不动主线（它们会重写 STATE 与 CORE.store）。
        if STATE.get("worker_cmd") or CREATE_ACTIVE:
            return False
        # 只有“正在离开的这条主线”自己还有活时才挡：别的 run 的私聊、
        # 连接检测、列会话都不该阻止用户把另一条记录设为当前主线。
        if active and active != run_id and _run_work_locked(active):
            return False
        STATE.update({
            "run_id": run_id, "turns": turns, "speaker": speaker,
            # 换 run 后模型必须按新 run 的 driver 重新取：先清空，免得顶部显示上一条 run 的模型
            "models": {"doubao": "", "workbuddy": ""},
            "model_drivers": {"doubao": "", "workbuddy": ""},
            "last_output": last_output, "busy": False, "busy_agent": None,
            "busy_since": None, "progress": None, "stopping": False,
            "pending": 0, "auto": False, "auto_rounds": 0,
            "auto_sign": 0, "auto_stop": None,
            "auto_fail": {}, "fail_hint": None,
            "status": f"已恢复，run={run_id}",
        })
        MODEL_CACHE.clear()
    if CORE is not None:
        CORE.store = store
    _ensure_run(run_id, store)
    if meta.state in ("frozen", "disputed"):
        # 分支要能接着操作，两侧子 run 也必须在 RUNS 里，否则列里找不到 lane
        for cid in _direct_children(run_id):
            _ensure_run(cid, RunStore(ROOT, run_id=cid))
    _sync_active()
    ev = _run_events(run_id)
    ev["cancel"].clear()
    ev["stop"].clear()
    CANCEL.clear()
    STOP.clear()
    return True


def _run_busy_reason(run_id: str) -> str:
    """单条 run 是否有在跑/排队的工作（补抓由调用方另查）。"""
    with LOCK:
        if (STATE.get("run_id") or "") == run_id and STATE.get("busy"):
            return "正在生成"
        rec = RUNS.get(run_id)
        if rec is not None:
            if rec.get("busy") or any(
                    lane.get("busy") for lane in (rec.get("lanes") or {}).values()):
                return "正在生成"
            if int(rec.get("pending") or 0) > 0:
                return "还有排队指令"
        if RUN_ACTIVE.get(run_id, 0) > 0:
            return "正在生成"
        if _pending_for(run_id) > 0:
            return "还有排队指令"
        for qname in QUEUES:
            for _kind, payload in QUEUES[qname]:
                if not isinstance(payload, dict):
                    continue
                if str(payload.get("run_id") or "") == run_id:
                    return "还有排队指令"
                key = _pending_key(payload)
                if key == run_id or key.startswith(run_id + "|"):
                    return "还有排队指令"
    return ""


def _delete_block_reason(run_id: str) -> str:
    """删除前置：分支中的父子不删，正在生成/排队/补抓的 run 也不删。"""
    rdir = os.path.join(ROOT, "runs", run_id)
    if not os.path.isdir(rdir):
        return "not_found"
    meta = RunMeta.load(rdir, run_id)
    if meta.kind == "discuss" and meta.state in ("frozen", "disputed"):
        return "这条会话正在分支中，先取消分支或完成合并再删除"
    if meta.kind == "direct" and meta.parent_id:
        pdir = os.path.join(ROOT, "runs", meta.parent_id)
        if os.path.isdir(pdir):
            pmeta = RunMeta.load(pdir, meta.parent_id)
            if pmeta.kind == "discuss" and pmeta.state in ("frozen", "disputed"):
                return "所属会话正在分支中，先取消分支或完成合并再删除"
    # RunStore 构造会补目录，所以必须放在 isdir 校验之后
    if RunStore(ROOT, run_id=run_id).patch_pending:
        return "这条会话还有补抓在途，稍后再删"
    with LOCK:
        # control 线程正在处理任一指令时不删：避免删到它手里的 store
        worker_cmd = bool(STATE.get("worker_cmd"))
    if worker_cmd:
        return "后台还有操作在跑，稍后再删"
    if meta.kind == "discuss":
        # 连带删除前，任何一条分叉子记录在跑都先拒绝，避免删到一半
        for cid in _direct_children(run_id):
            if RunStore(ROOT, run_id=cid).patch_pending:
                return "分叉子记录还有补抓在途，稍后再删"
            why = _run_busy_reason(cid)
            if why:
                return f"分叉子记录{why}，稍后再删"
    why = _run_busy_reason(run_id)
    if why:
        return f"这条会话{why}，稍后再删"
    return ""


def _delete_run_tree(run_id: str) -> list:
    """删除一条 Patchbay 记录；主线会连带删掉它全部分叉子记录。

    只动 runs/<id>/ 与内存登记，绝不删除或切换豆包、WB 客户端里的原始会话。
    """
    meta = RunMeta.load(os.path.join(ROOT, "runs", run_id), run_id)
    targets = [run_id]
    if meta.kind == "discuss":
        targets.extend(x for x in _direct_children(run_id) if x not in targets)
    errors = []
    for target in targets:
        d = os.path.join(ROOT, "runs", target)
        if not os.path.isdir(d):
            continue
        try:
            shutil.rmtree(d)
        except Exception as e:      # 部分失败时仍清理已经删掉的登记
            errors.append(f"{target}: {e}")
    removed = [t for t in targets
               if not os.path.isdir(os.path.join(ROOT, "runs", t))]
    with LOCK:
        # 守卫已挡住排队；这里再兜底清掉并发塞进来的目标指令
        for qname in QUEUES:
            keep = []
            for kind, payload in QUEUES[qname]:
                if isinstance(payload, dict):
                    pr = str(payload.get("run_id") or "")
                    key = _pending_key(payload)
                    hit = pr in removed or any(
                        key == t or key.startswith(t + "|") for t in removed)
                    if hit:
                        if payload.get("pending_key"):
                            _pending_dec_locked(payload)
                        continue
                keep.append((kind, payload))
            QUEUES[qname][:] = keep
        released = False
        for target in removed:
            RUNS.pop(target, None)
            RUN_EVENTS.pop(target, None)
            if RUN_ACTIVE.pop(target, 0):
                released = True
            for key in [k for k in PENDING
                        if k == target or k.startswith(target + "|")]:
                PENDING.pop(key, None)
            for key in [k for k in PENDING_LANES if k[0] == target]:
                PENDING_LANES.pop(key, None)
        if released:
            # 兜底：若并发塞进来的 ask 刚登记过 active 计数，唤醒等它的控制线程
            with RUN_IDLE:
                RUN_IDLE.notify_all()
        if STATE.get("run_id") in removed:
            STATE.update({
                "status": "未开始", "run_id": "", "turns": [], "speaker": "doubao",
                "last_output": "", "busy": False, "busy_agent": None,
                "busy_since": None, "progress": None, "stopping": False,
                "pending": 0, "auto": False, "auto_rounds": 0,
                "auto_sign": 0, "auto_stop": None,
                "auto_fail": {}, "fail_hint": None,
            })
    # 控制台还握着被删 run 的 store 时一并松开，下一条消息会新开会话
    if (CORE is not None and getattr(CORE, "store", None) is not None
            and getattr(CORE.store, "run_id", "") in removed):
        CORE.store = None
    if errors:
        raise RuntimeError("；".join(errors))
    return removed


# 组长（Codex 等外部接入方）凭据：本机文件，删掉即撤销，重启后重新生成。
LEADER_LABEL = config.LEADER_LABEL
LEADER_TOKEN_FILE = str(config.LEADER_TOKEN_FILE)

# 老板专属操作：组长可以主持（绑定/续会/点名/读记录），但不能替老板拍板或改环境。
LEADER_BLOCKED = {
    "/api/new", "/api/stop", "/api/auto", "/api/model",
    "/api/doubao_mode", "/api/approve", "/api/delete", "/api/runs/gc",
    "/api/update/apply",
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
    """业务逻辑集合。PB_FORK=0 时自己就是执行线程；PB_FORK=1 时无自身线程，
    由 control / 两条 lane 线程调用其中的方法（适配器随线程各自持有）。"""

    def __init__(self):
        super().__init__(daemon=True)
        self.store = None
        self._desk_up = False
        self._desk_next_try = 0.0  # 桌面端拉起失败后的下次重试时间
        self._desk_note = ""

    def _ad(self, name, driver=""):
        driver = driver or driver_for(name)
        if driver == "cdp:doubao":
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
            cur = relay._CACHE.get((name, driver))
            if cur is not None and not str(getattr(cur, "cdp", "")).endswith(f":{config.DOUBAO_CDP_PORT}"):
                # 旧版本可能缓存过网页版适配器，统一换回桌面版
                relay.drop_adapter(name, driver)
                with LOCK:
                    MODEL_CACHE.pop(name, None)
        ad = relay.get_adapter(name, driver)
        if driver == "cdp:doubao":
            with LOCK:
                if self._desk_up:
                    STATE["doubao_channel"] = f"桌面版 {config.DOUBAO_CDP_PORT}"
                elif self._desk_note:
                    STATE["doubao_channel"] = "桌面端未就绪：" + self._desk_note[:80]
                else:
                    STATE["doubao_channel"] = "桌面端未就绪"
        return ad

    @staticmethod
    def set_status(text):
        with LOCK:
            STATE["status"] = text

    def run(self):
        """PB_FORK=0 的旧路径：单 Worker 直取 CMD，行为与改造前一致。"""
        while True:
            kind, payload = CMD.get()
            # 每接一条新指令就解除"停止"状态，否则停止过后一条指令会被吞掉
            CANCEL.clear()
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
                elif kind == "resend":
                    self.on_resend(payload)
                elif kind == "switch_desktop":
                    self.on_switch_desktop(payload)
                elif kind == "ask":
                    payload["_ask_started"] = True
                    turn = self._ask_now(
                        payload.get("lane") or "workbuddy",
                        payload.get("text") or "",
                        direct=bool(payload.get("direct")),
                        quiet=bool(payload.get("quiet")),
                        store=_store_of(payload),
                        timeout=int(payload.get("timeout") or 0),
                        persist=bool(payload.get("persist", True)),
                    )
                    if payload.get("box") is not None:
                        payload["box"]["turn"] = turn
                elif kind == "fold":
                    self.on_fold(payload)
                elif kind == "fork":
                    self.on_fork(payload)
                elif kind == "merge":
                    self.on_merge(payload)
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
        driver = self._bound_driver(self.store, name) if self.store else driver_for(name)
        if driver == "cdp:doubao":
            from patchbay import _desk
            ok, why = _desk.ensure()
            if not ok:
                with LOCK:
                    STATE["bound"][name] = {"ok": False, "why": why}
                    STATE["status"] = f"{name}：失败 {why}"
                return
            relay.drop_adapter(name, driver)   # 换了通道就重建适配器
        ok, why = self._ad(name, driver).ready()
        with LOCK:
            STATE["bound"][name] = {"ok": ok, "why": why}
            STATE["status"] = f"{name}：{'已绑定' if ok else '失败 ' + why}"

    def _host_turn(self, text: str, agent: str = "host", store=None, echo: bool = True,
                   broadcast_id: str = ""):
        """主持人的话也作为一轮记进页面和流水：老板记 host，组长记 leader。

        发给子 run 的话只写它自己的目录（store=子 run、echo=False），
        不能混进主线的实时轮次。双发时两边的 host turn 共享 broadcast_id。
        """
        turn = Turn(
            id="", agent=agent, prompt="", output=text, status="ok",
            started_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            ended_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            duration_ms=0, raw_ref="",
            extra={"broadcast_id": broadcast_id} if broadcast_id else {},
        )
        target = store if store is not None else self.store
        if target:
            target.save(turn)
        if echo:
            with LOCK:
                STATE["turns"].append({
                    "id": turn.id, "agent": agent, "status": "ok",
                    "output": text, "ms": 0, "reason": "", "prompt": "",
                    "broadcast_id": broadcast_id or "",
                })
        return turn

    def on_host(self, text, agent="host"):
        """HTTP 侧要往会议记录里补一条主持发言（如老板批准开工）时走这里。"""
        text = (text or "").strip()
        if text:
            self._host_turn(text, agent=agent)

    def _check_session(self, lane: str, sid: str, timeout: int = 45, driver: str = ""):
        """让该 lane 的常驻线程做只读就绪/存在性校验，不在 HTTP/control 线程碰适配器。"""
        ev, box = threading.Event(), {}
        _q_push(lane, ("session_check",
                       {"lane": lane, "sid": sid, "driver": driver,
                        "ev": ev, "box": box}))
        if not ev.wait(timeout):
            raise SessionUnavailable(f"{lane} 未就绪（{timeout}s 超时）")
        if "error" in box:
            raise SessionUnavailable(f"{lane}: {box['error']}")
        if not box.get("ok"):
            raise SessionUnavailable(f"{lane}: {box.get('why') or '未就绪'}")
        if box.get("exists") is False:
            raise SessionMissing(lane)
        return box

    def _activate(self, store):
        """把一个新建 run 切为当前主线（STATE 重置只在这里发生一次）。"""
        with LOCK:
            STATE["run_id"] = store.run_id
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
            STATE["status"] = f"开始，run={store.run_id}"
        _ensure_run(store.run_id, store)
        _sync_active()
        STOP.clear()

    def _create_session(self, bind, topic=""):
        """V1 唯一创建入口：占用检查 → 就绪/存在性 → 建 run/bind → 切 active。

        调用方必须先过 _authoritative_block（忙→409），这里只负责串行建。
        步 2.6：两槽都能选 driver；步 7（第二步）：允许两槽同 driver，
        由 _ask_now 按 driver 串行（同一客户端/页面的操作不会并发）。
        非 CDP（openai）槽没有客户端会话，不要求 session_id、不做就绪校验。
        """
        info = {x["lane"]: x for x in bind_lanes(bind or {})}
        for lane in LANE_NAMES:
            item = info.get(lane) or {}
            if item.get("driver") == "openai":
                # 内置 driver 没有客户端会话；界面上残留的会话 id 一律清掉
                if str(item.get("session_id") or "").strip():
                    logging.info("槽 %s 用内置 driver，忽略会话 %s", lane,
                                 item.get("session_id"))
                item["session_id"] = ""
                item["title"] = ""
            elif not str(item.get("session_id") or "").strip():
                raise ValueError("两边都要选会话")
        sids_ = [str((info.get(lane) or {}).get("session_id") or "").strip()
                 for lane in LANE_NAMES]
        if sids_[0] and sids_[0] == sids_[1]:
            raise ValueError("两边不能选同一个会话")
        with CREATE_LOCK:
            # 占用检查便宜，先做；同一 sid 只允许一个活跃 run（内置 driver 无 sid）
            for lane in LANE_NAMES:
                sid = (info[lane].get("session_id") or "").strip()
                if not sid:
                    continue
                hit = _session_busy_locked(sid, lane)
                if hit:
                    raise SessionBusy(hit)
            # 就绪与 WB 存在性（只读，不切会话）；只对 cdp:* 做，失败不建 run
            for lane in LANE_NAMES:
                sid = (info[lane].get("session_id") or "").strip()
                if not sid:
                    continue
                self._check_session(lane, sid,
                                    driver=info[lane].get("driver") or "")
            now = time.strftime("%Y-%m-%dT%H:%M:%S")
            title = (topic or "").strip() or ("新会话 · " + time.strftime("%H:%M"))
            store = RunStore(ROOT)
            try:
                meta = RunMeta(run_id=store.run_id, kind="discuss", state="running",
                               topic=title, created_at=now, updated_at=now)
                meta.save(store.dir)
                store.meta = meta
                store.bind({
                    "topic": title, "at": now, "ts": int(time.time()),
                    "lanes": [{"lane": lane,
                               "driver": info[lane].get("driver") or "",
                               "session_id": info[lane].get("session_id") or "",
                               "title": info[lane].get("title") or ""}
                              for lane in LANE_NAMES],
                    "broadcast_shared": [],
                })
                self.store = store
                self._activate(store)
            except Exception:
                shutil.rmtree(store.dir, ignore_errors=True)
                raise
            return store

    def on_session_new(self, payload):
        """POST /api/session/new：建 Patchbay 会话，不 ask。"""
        global CREATE_ACTIVE
        box = payload.setdefault("box", {})
        try:
            store = self._create_session(payload.get("bind") or {}, "")
            box["run_id"] = store.run_id
        except SessionBusy as e:
            box["error"] = "session_busy"
            box["code"] = 409
            box["run_id"] = e.run_id
        except SessionMissing as e:
            box["error"] = "会话可能已失效，请重新选择（" \
                + relay.PERSONA_NAME.get(e.lane, e.lane) + "）"
            box["code"] = 409
        except SessionUnavailable as e:
            box["error"] = str(e)
            box["code"] = 503
        except ValueError as e:
            box["error"] = str(e)
            box["code"] = 400
        except Exception as e:
            box["error"] = str(e)
            box["code"] = 500
        finally:
            CREATE_ACTIVE = False
            ev = payload.get("ev")
            if ev is not None:
                ev.set()

    def on_start(self, topic, bind=None, role="boss"):
        global CREATE_ACTIVE
        _sync_active()
        try:
            self._create_session(bind or {}, topic)
        except SessionBusy as e:
            self.set_status(f"会话已被 {e.run_id} 占用，先结束那一场")
            return
        except SessionMissing as e:
            self.set_status("会话可能已失效，请重新选择（"
                            + relay.PERSONA_NAME.get(e.lane, e.lane) + "）")
            return
        except Exception as e:
            self.set_status(f"创建失败：{e}")
            return
        finally:
            CREATE_ACTIVE = False
        # 话题先给小陈；之后两人轮流接对方的原话。
        leader = role == "leader"
        self._host_turn(("话题：" if not leader else role_say(role)) + topic,
                        agent=role_agent(role))
        self._submit_ask("workbuddy", (role_say(role) + topic) if leader else topic,
                         store=self.store)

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

    def _driver_for_lane(self, name):
        """当前 run 里这个槽的 driver；没有 run 时按位置默认（老行为）。"""
        st = self.store
        if st is not None:
            return self._bound_driver(st, name)
        return driver_for(name)

    def on_sessions(self, payload):
        target, ev, box = payload[0], payload[1], payload[2]
        drv = payload[3] if len(payload) > 3 else ""
        drv = drv or self._driver_for_lane(target)
        try:
            ad = self._ad(target, drv)
            # 内置 driver 没有「客户端会话」这个概念：不询问、不拉起、不算绑定失败。
            # 前端拿到 builtin=True 就不该再拿空列表铺红字。
            if not getattr(ad, "has_sessions", True):
                box["items"] = []
                box["current"] = ""
                box["builtin"] = True
                with LOCK:
                    STATE["bound"][target] = {"ok": True, "why": "内置 driver，无客户端会话",
                                              "id": "", "builtin": True}
                return
            box["items"] = ad.sessions()
            box["current"] = ad.current_session()
            try:
                model = ad.current_model()
            except Exception:
                model = ""
            with LOCK:
                STATE["bound"][target] = {"ok": True, "why": "会话列表正常",
                                          "id": str(box.get("current") or "")}
                if model:
                    STATE["models"][target] = model
                    STATE["model_drivers"][target] = drv
        except Exception as e:
            box["error"] = str(e)
            with LOCK:
                STATE["bound"][target] = {"ok": False, "why": str(e)[:120]}
        finally:
            ev.set()

    def on_models(self, payload):
        target, ev, box = payload
        try:
            drv = self._driver_for_lane(target)
            ad = self._ad(target, drv)
            # 内置 driver 的模型：网关/上游能探到就列全部模型，否则退回配置里的单个模型
            fn_cur = getattr(ad, "current_model", None)
            fn_items = getattr(ad, "models", None)
            box["current"] = str(fn_cur() or "") if callable(fn_cur) else ""
            items = list(fn_items() or []) if callable(fn_items) else []
            labels = {}
            configured = False
            if drv == "openai":
                conf = upstream.configured_models()
                if conf:
                    # 主界面顶部的下拉只列配置弹窗里保存的模型清单
                    items = [m["id"] for m in conf]
                    labels = {m["id"]: m["name"] for m in conf if m.get("name")}
                    configured = True
                else:
                    try:
                        ids = upstream.probe(timeout=1.0)
                    except Exception:
                        ids = None
                    if ids:
                        items = ids
            box["items"] = items
            box["builtin"] = not getattr(ad, "has_sessions", True)
            box["driver"] = drv
            if labels:
                box["labels"] = labels
            if configured:
                box["configured"] = True
            with LOCK:
                if box["current"]:
                    STATE["models"][target] = box["current"]
                STATE["model_drivers"][target] = drv
                MODEL_CACHE[target] = {"items": box["items"], "at": time.time(),
                                       "labels": labels, "configured": configured,
                                       "driver": drv, "current": box["current"]}
        except Exception as e:
            box["error"] = str(e)
        finally:
            ev.set()

    def on_model(self, payload):
        target, name, ev, box = payload
        try:
            drv = self._driver_for_lane(target)
            ad = self._ad(target, drv)
            if drv == "openai":
                name = str(name or "").strip()
                if not name:
                    raise RuntimeError("模型名不能为空")
                ids = None
                conf = upstream.configured_models()
                if conf:
                    ids = [m["id"] for m in conf]
                else:
                    try:
                        ids = upstream.probe(timeout=1.0)
                    except Exception:
                        ids = None
                if ids and name not in ids:
                    raise RuntimeError(("模型不在配置清单里：" if conf else "上游没有这个模型：") + name)
                if not _save_builtin_lane_model(target, name):
                    raise RuntimeError("写入内置模型配置失败")
                box["current"] = name
                with LOCK:
                    # 两槽各选各的：只改这个槽位的当前模型
                    STATE["models"][target] = name
                    STATE["model_drivers"][target] = "openai"
                    c = MODEL_CACHE.get(target)
                    if c is not None:
                        c["current"] = name
                        c["driver"] = "openai"
                    STATE["status"] = f"{target} 模型：{name}"
                return
            fn = getattr(ad, "set_model", None)
            if not callable(fn):
                raise RuntimeError("这个 driver 不支持在界面里切模型")
            box["current"] = fn(name)
            with LOCK:
                STATE["models"][target] = box["current"]
                STATE["model_drivers"][target] = drv
                c = MODEL_CACHE.get(target)
                if c is not None:
                    c["current"] = box["current"]
                    c["driver"] = drv
                STATE["status"] = f"{target} 模型：{box['current']}"
        except Exception as e:
            box["error"] = str(e)
            with LOCK:
                STATE["status"] = f"切换模型失败：{e}"
        finally:
            ev.set()

    def on_switch_desktop(self, payload):
        """把右槽（小陈）切到本地 WorkBuddy 桌面端（CDP 入口），供失败提示条
        的「切到 WorkBuddy 桌面端」和空载提示框的「拉起 WorkBuddy 桌面端」共用。"""
        payload = payload or {}
        rid = str(payload.get("run_id") or "").strip()
        box = payload.get("box")
        if box is None:
            box = payload["box"] = {}
        try:
            ok = _wb.ensure(port=config.WORKBUDDY_CDP_PORT, wait=45, minimize_window=True)
            if not ok:
                why = _wb.last_reason() or "调试端口没起来"
                box.update({"ok": False, "code": 502,
                            "error": f"WorkBuddy 桌面端没起来：{why}"})
                return
            ad = self._ad("workbuddy", "cdp:workbuddy")
            ok_ready, why_ready = ad.ready()
            if not ok_ready:
                box.update({"ok": False, "code": 503,
                            "error": f"WorkBuddy 桌面端还没就绪：{why_ready or '未知原因'}"})
                return
            rdir = os.path.join(ROOT, "runs", rid) if rid else ""
            existing_sid = ""
            existing_title = ""
            if rdir and os.path.isdir(rdir):
                try:
                    for it in load_bind(rdir)["lanes"]:
                        if it.get("lane") == "workbuddy":
                            existing_sid = str(it.get("session_id") or "")
                            existing_title = str(it.get("title") or "")
                            break
                except Exception:
                    pass
            sid = str(payload.get("sid") or existing_sid or "").strip()
            title = str(payload.get("title") or existing_title or "").strip()

            def usable(s):
                s = str(s or "").strip()
                if not s:
                    return False
                try:
                    return bool(ad.session_exists(s))
                except Exception:
                    return False

            try:
                cur = str(ad.current_session() or "").strip()
            except Exception:
                cur = ""
            if not usable(sid):
                sid = ""
                if usable(cur):
                    sid = cur
                else:
                    occ = occupation_map(ROOT)
                    try:
                        cands = ad.sessions() or []
                    except Exception:
                        cands = []
                    for c in cands:
                        if not isinstance(c, dict):
                            continue
                        cid = str(c.get("id") or "").strip()
                        if not cid:
                            continue
                        busy = (occ.get("workbuddy:" + cid)
                                or occ.get("doubao:" + cid) or "")
                        if busy and busy != rid:
                            continue
                        if usable(cid):
                            sid = cid
                            title = str(c.get("title") or title)
                            break
            if not sid or not usable(sid):
                box.update({"ok": False, "code": 404,
                            "error": "WorkBuddy 桌面端里没有可用会话，请先在桌面端打开或新建一条小陈会话"})
                return
            need_switch = True
            if cur == sid:
                need_switch = False
            if need_switch:
                ad.open_session(sid)
                try:
                    cur2 = str(ad.current_session() or "").strip()
                except Exception:
                    cur2 = ""
                if cur2 != sid:
                    box.update({"ok": False, "code": 409,
                                "error": f"切换 WorkBuddy 会话失败：当前 {cur2 or '未知'} != 目标 {sid}"})
                    return
            if rdir and os.path.isdir(rdir):
                if not _write_bind_lane_desktop(rdir, sid, title):
                    box.update({"ok": False, "code": 500,
                                "error": "写入会话绑定失败（bind.json）"})
                    return
            try:
                relay.drop_adapter("workbuddy", "openai")
            except Exception:
                pass
            try:
                cur_model = str(ad.current_model() or "")
            except Exception:
                cur_model = ""
            msg = f"已切到 WorkBuddy 桌面端（小陈 · {sid[:8]}）"
            with LOCK:
                STATE["bound"]["workbuddy"] = {
                    "ok": True, "why": "已切到 WorkBuddy 桌面端", "id": sid}
                MODEL_CACHE.pop("workbuddy", None)
                STATE["models"]["workbuddy"] = cur_model
                STATE["model_drivers"]["workbuddy"] = "cdp:workbuddy"
                if rid and STATE.get("run_id") == rid:
                    STATE["fail_hint"] = None
                    STATE["status"] = msg
                rec = RUNS.get(rid) if rid else None
                if rec is not None:
                    rec["fail_hint"] = None
                    rec["status"] = msg
            _sync_active()
            box.update({"ok": True, "sid": sid, "title": title,
                        "driver": "cdp:workbuddy", "status": msg})
        except Exception as e:
            box.update({"ok": False, "code": 500,
                        "error": f"切到 WorkBuddy 桌面端失败：{e}"})

    def on_open(self, payload):
        target, sid = payload["target"], payload["id"]
        ev, box = payload.get("ev"), payload.get("box")
        sid = str(sid).strip()
        self.set_status(f"切换 {target} 会话…")
        try:
            ad = self._ad(target, self._driver_for_lane(target))
            # 内置 driver 没有会话可切，这段整体跳过（前端本就不该发这个请求）
            if not getattr(ad, "has_sessions", True):
                with LOCK:
                    STATE["status"] = f"{target} 用的是内置 driver，没有客户端会话"
                if box is not None:
                    box["ok"] = False
                    box["error"] = "这个槽位用的是内置 driver，没有客户端会话可切"
                return
            ad.open_session(sid)
            # 一致性校验：适配器必须真的停在这条会话上才允许报成功。
            # 只信 open_session 的返回值不够——点击被浮层吞掉、goto 落点不对时
            # 它可能仍然返回 True，随后前端就会继续拿错会话发消息。
            try:
                cur = str(ad.current_session() or "").strip()
            except Exception:
                cur = ""
            if cur != sid:
                raise RuntimeError(
                    f"session_switch_failed: 当前 {cur or '未知'} != 目标 {sid}")
            with LOCK:
                STATE["status"] = f"{target} 已切到会话 {sid}"
                bound = STATE["bound"].setdefault(target, {})
                bound.update({"ok": True, "why": "会话列表正常", "id": sid})
            if box is not None:
                box["ok"] = True
                box["current"] = cur
        except Exception as e:
            with LOCK:
                STATE["status"] = f"切换失败：{e}"
            if box is not None:
                box["error"] = str(e)
        finally:
            if ev is not None:
                ev.set()

    def on_next(self, interject, bind=None, role="boss", run_id="", pending_key="",
                broadcast_id="", auto=False):
        """返回 True 表示已交给 lane；False 表示拒绝，调用方释放 PENDING。"""
        raw_all = (interject or "").strip()
        target, direct_text = relay.parse_mention(raw_all)
        leader = role == "leader"
        say = role_say(role)
        host_agent = role_agent(role)
        rid = (run_id or "").strip()

        # 定向到已有的非主线 run（双列 dual-send / 子 run 续聊）：发给它自己的 lane
        if FORK and rid and (self.store is None or rid != self.store.run_id):
            st = RunStore(ROOT, run_id=rid)
            meta = RunMeta.load(st.dir, rid)
            if meta.kind == "direct" and meta.state == "running":
                text = direct_text.strip() if target else raw_all
                if not text:
                    self.set_status("输入为空")
                    return False
                lane = meta.origin_lane if meta.origin_lane in LANE_NAMES else "doubao"
                self._host_turn((say + text) if leader else text,
                                agent=host_agent, store=st, echo=False,
                                broadcast_id=broadcast_id)
                self._submit_ask(lane, (say + text) if leader else text,
                                 store=st, direct=True, pending_key=pending_key)
                return True
            self.set_status(f"run {rid} 不可接收指令（{meta.kind}/{meta.state}）")
            return False

        # 主线下一轮必须等上一轮结束并落盘，否则会读到旧的 speaker/last_output
        if FORK and self.store is not None:
            rid = self.store.run_id
            with RUN_IDLE:
                while RUN_ACTIVE.get(rid, 0) > 0:
                    RUN_IDLE.wait()
            ev = _run_events(rid)
            if ev["cancel"].is_set() or ev["stop"].is_set():
                # 老板重新发消息 = 从「已停止」继续；自动接力不能复活已停止的 run，
                # 否则点了停止还会被自动回合重新拉起来。
                if auto or role != "boss":
                    self.set_status("已停止")
                    return False
                ev["cancel"].clear()
                ev["stop"].clear()
                with LOCK:
                    CANCEL.clear()
                    STOP.clear()
                self.set_status("继续")

        # V1 空 run：新建会话后的第一句不“接上一条”，直接问；
        # 主题取首行去换行截 24 字，不调模型。
        if FORK and self.store is not None:
            with LOCK:
                empty = not STATE["turns"]
            if empty:
                text = direct_text.strip() if target else raw_all
                if not text:
                    self.set_status("输入一句话开始新对话")
                    return False
                lane = target or "workbuddy"
                first = ((text.strip().splitlines() or [""])[0] or "").strip()[:24]
                meta = RunMeta.load(self.store.dir, self.store.run_id)
                meta.topic = first
                meta.updated_at = time.strftime("%Y-%m-%dT%H:%M:%S")
                meta.save(self.store.dir)
                head = say if leader else ("话题：" if not target else "")
                self._host_turn(head + text, agent=host_agent)
                self._submit_ask(lane, (say + text) if leader else text,
                                 store=self.store, pending_key=pending_key)
                return True

        # 没有正在进行的 run：第一条消息直接开新会话，不再要求先点「开始」
        if not self.store:
            text = direct_text.strip() if target else raw_all
            if not text:
                self.set_status("输入一句话开始新对话")
                return False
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
                self._submit_ask(target, (say + text) if leader else text,
                                 store=self.store, direct=True,
                                 pending_key=pending_key)
            else:
                self._host_turn(("话题：" if not leader else say) + text,
                                agent=host_agent)
                self._submit_ask("workbuddy", (say + text) if leader else text,
                                 store=self.store, pending_key=pending_key)
            return True

        # @某人 = 单聊：只让被点名的一侧回答，但记录仍写进当前研讨会（不新建私聊 run）
        if target:
            text = direct_text.strip()
            if not text:
                self.set_status(f"@{target} 后面没有内容")
                return False
            self._host_turn(say + raw_all, agent=host_agent)
            self._submit_ask(target, (say + text) if leader else text,
                             store=self.store, direct=True,
                             pending_key=pending_key)
            return True
        if FORK and self.store is not None:
            meta = RunMeta.load(self.store.dir, self.store.run_id)
            if meta.state in ("frozen", "disputed", "merged"):  # disputed=旧数据兼容
                self.set_status(f"主线 {meta.state}，先合并/收口再继续")
                return False
        with LOCK:
            who = STATE["speaker"]
            last = STATE["last_output"]
            raw = raw_all
            turns = list(STATE["turns"])
            if raw:
                # 老板/组长插话 = 新指令，轮数从这一轮重新算
                STATE["auto_rounds"] = 0
                STATE["auto_sign"] = 0
                STATE["auto_stop"] = None
        # 私聊转讨论：最近一轮成功回合是 @私聊 → 先让该侧向对方做一轮问题描述，
        # 完成后由 lane 线程把描述直接交给对方，避免对方完全不知道刚才聊了什么。
        last_ok = next((t for t in reversed(turns)
                        if t.get("agent") in LANE_NAMES
                        and t.get("status") == "ok"), None)
        if FORK and self.store is not None and last_ok and last_ok.get("direct"):
            lane_a = last_ok["agent"]
            if raw:
                self._host_turn(say + raw, agent=host_agent)
            self._submit_ask(lane_a, _bridge_prompt(lane_a, raw), store=self.store,
                             pending_key=pending_key,
                             forward_lane=relay.other(lane_a))
            return True
        # 纯接力：取最后一条模型回合的「有效输入」（§5.5）：
        # ok → 它的 output；非 ok（失败/中断）→ 它的 prompt 原文（从 turn 文件读，不用截断版）。
        src = next((t for t in reversed(turns)
                    if t.get("agent") in LANE_NAMES), None)
        if src and src.get("status") == "ok":
            base = str(src.get("output") or "")
        elif src:
            base = _full_turn_prompt(self.store, src)
        else:
            base = ""
        text = base.strip()
        if raw:
            text = (text + "\n\n" if text else "") + say + raw
        if raw:
            self._host_turn(say + raw, agent=host_agent)
        if not text.strip():
            self.set_status("没有可发送的内容")
            return False
        self._submit_ask(who, text, store=self.store, pending_key=pending_key)
        return True

    def on_new(self):
        """新对话：清空实时会话（V2 起不再触发复盘）。"""
        _sync_active()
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

    @staticmethod
    def _bound_driver(store, name):
        """该 run 里这个槽的 driver；读不到就按位置默认（老档案行为不变）。"""
        try:
            bind = load_bind(store.dir)
            return lane_driver(name, bind)
        except Exception:
            return driver_for(name)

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

    def _set_run_progress(self, rid, name, token, p):
        """私聊独立 run 的思考进度：与主线同一套结构，写进 RUNS 记录。"""
        with LOCK:
            rec = RUNS.get(rid)
            if rec is None or rec.get("busy_agent") != name or rec.get("stopping"):
                return
            cur = rec.get("progress") or {}
            if cur.get("token") and cur["token"] != token:
                return
            q = dict(p or {})
            q["agent"] = name
            q["token"] = token
            q["updated_at"] = time.time()
            q["steps"] = (q.get("steps") or [])[:5]
            if "started_at" not in q and cur.get("started_at"):
                q["started_at"] = cur["started_at"]
            rec["progress"] = q

    def _submit_ask(self, name, text, *, store=None, direct=False, quiet=False,
                    persist=True, timeout=0, timing=True, pending_key="",
                    forward_lane=""):
        """fork 下投给 lane 常驻线程；旧路径同步执行，保持 v1 行为。"""
        if FORK:
            return self._enqueue_ask(name, text, store=store, direct=direct,
                                     quiet=quiet, persist=persist,
                                     timeout=timeout, timing=timing,
                                     pending_key=pending_key,
                                     forward_lane=forward_lane)
        return self._ask_now(name, text, direct=direct, quiet=quiet, store=store,
                             timeout=timeout, persist=persist)

    def _ask_sync(self, name, text, *, store=None, direct=False, quiet=False,
                  persist=False, timeout=0):
        if FORK:
            return self._ask_wait(name, text, store=store, direct=direct,
                                  quiet=quiet, persist=persist, timeout=timeout)
        return self._ask_now(name, text, direct=direct, quiet=quiet, store=store,
                             timeout=timeout, persist=persist)

    def _enqueue_ask(self, name, text, *, store=None, direct=False, quiet=False,
                     persist=True, timeout=0, timing=True, pending_key="",
                     forward_lane=""):
        """把一条真实发言投给该 lane 的常驻线程；调用方立即返回。"""
        run_store = store or self.store
        if run_store is None:
            self.set_status("没有可写入的 run")
            return
        active = bool(FORK and self.store is not None
                      and run_store.run_id == self.store.run_id)
        if active:
            with RUN_IDLE:
                RUN_ACTIVE[run_store.run_id] = RUN_ACTIVE.get(run_store.run_id, 0) + 1
        _q_push(name, ("ask", {
            "lane": name, "run_id": run_store.run_id, "text": text,
            "direct": direct, "quiet": quiet, "persist": persist,
            "timeout": timeout, "timing": timing, "active": active,
            "pending_key": pending_key,
            "forward": {"lane": forward_lane} if forward_lane else {},
        }))

    def _ask_wait(self, name, text, *, store=None, direct=False, quiet=False,
                  persist=False, timeout=0, timing=False):
        """内部同步问句（互评/复盘）：等 lane 线程回结果。"""
        run_store = store or self.store
        ev = threading.Event()
        box = {}
        _q_push(name, ("ask", {
            "lane": name, "run_id": run_store.run_id if run_store else "",
            "text": text, "direct": direct, "quiet": quiet,
            "persist": persist, "timeout": timeout, "timing": timing,
            "active": False, "ev": ev, "box": box,
        }))
        ev.wait()
        if "error" in box:
            raise box["error"]
        return box.get("turn")

    def _ask_now(self, name, text, direct=False, quiet=False, store=None, timeout=0,
                 persist=True, active_counted=False, bridge=False, resend=False,
                 model_override=""):
        """在 lane 线程内真正驱动 harness；turn 落盘先于 busy 释放。"""
        # WorkBuddy / 豆包都可能跑长任务（抓日志、改代码）；统一给 15 分钟，
        # 中途可用「停止」中断，不能因为 4 分钟没答完就把已经生成的回答丢掉。
        timeout = timeout or 900
        run_store = store or self.store
        active_id = self.store.run_id if self.store is not None else ""
        independent = run_store is not None and run_store.run_id != active_id
        if FORK and run_store is not None:
            ev = _run_events(run_store.run_id)
        else:
            ev = {"cancel": CANCEL, "stop": STOP}
        if ev["cancel"].is_set():
            self.set_status("已停止")
            ev["stop"].clear()
            if active_counted and run_store is not None:
                _release_run_active(run_store.run_id)
            return None
        ev["stop"].clear()
        # 步 7：先按 driver 加锁再进入整条 ask（含切会话/重试/补抓/落盘）；
        # 等待期间允许被停止：拿到锁后再看一次 cancel。
        try:
            _drv_hint = (self._bound_driver(run_store, name)
                         if run_store is not None else self._driver_for_lane(name))
        except Exception:
            _drv_hint = ""
        _drv_lock = _driver_lock(_drv_hint)
        if _drv_lock is not None:
            _drv_lock.acquire()
            if ev["cancel"].is_set():
                _drv_lock.release()
                self.set_status("已停止")
                ev["stop"].clear()
                if active_counted and run_store is not None:
                    _release_run_active(run_store.run_id)
                return None
        token = uuid.uuid4().hex
        started = time.time()
        t0 = started
        handoff = None
        turn = None
        drv = ""
        fail_attempt = 0
        ctx_mode = False
        ctx_records = None
        ctx_epoch = 1
        ctx_origin = "host"
        ctx_include_user = True
        try:
            with LOCK:
                if independent:
                    rec = RUNS.get(run_store.run_id)
                    if rec is None:
                        rec = _new_run_record(run_store.run_id, "direct", "running")
                        RUNS[run_store.run_id] = rec
                    rec.update({"busy": True, "busy_agent": name,
                                "busy_since": started,
                                "progress": {
                                    "agent": name, "token": token,
                                    "started_at": started, "phase": "waiting",
                                    "label": "准备中", "step": "", "steps": [],
                                    "source": "fallback", "updated_at": started,
                                },
                                "status": f"{name} 正在生成…"})
                    lane_rec = rec["lanes"].setdefault(
                        name, {"busy": False, "pending": 0})
                    lane_rec["busy"] = True
                else:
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
            if not independent:
                self.set_status(f"{name} 正在生成…")
            _sync_active()
            try:
                drv = (self._bound_driver(run_store, name) if run_store is not None
                       else self._driver_for_lane(name))
                ad = self._ad(name, drv)
                # 两边都必须回到绑定的会话再发；切不过去就报错，不能发到当前碰巧打开的会话。
                # 内置 driver 没有客户端会话，跳过整段核对。
                if run_store is not None and getattr(ad, "has_sessions", True):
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
                    if independent:
                        self._set_run_progress(run_store.run_id, name, token, p)
                    else:
                        self._set_progress(name, token, p)

                def set_phase(label):
                    on_progress({
                        "phase": "thinking", "label": label,
                        "step": "", "steps": [], "source": "retry",
                        "elapsed_ms": int((time.time() - started) * 1000),
                    })
                    with LOCK:
                        if independent:
                            rec_ = RUNS.get(run_store.run_id)
                            if rec_ is not None:
                                rec_["status"] = label
                        else:
                            STATE["status"] = label

                send_text = text
                ctx_mode = bool(str(drv) == "openai" and not quiet
                                and run_store is not None)
                if ctx_mode:
                    ctx_records, ctx_epoch = _ctx_header(run_store, name, drv)
                    ctx_origin = _ctx_origin_for(run_store, name)
                    view, _diag = ctx.build_view(ctx_records)
                    if (resend and view and view[-1].get("role") == "user"
                            and view[-1].get("content") == text):
                        # 重发上一轮（openai）：失败轮的 user 原文已在 ctx 里，不重复追加
                        send_text = list(view)
                        ctx_include_user = False
                    else:
                        send_text = list(view) + [{"role": "user", "content": text}]
                elif not quiet:
                    # V2：默认注入身份约束 + 交接标记，不再依赖自动开关
                    send_text = (text.rstrip() + "\n\n" + relay.role_guard(name)
                                 + "\n\n" + relay.auto_guard())
                attempt = 0
                fail_attempt = 0
                turn = None
                tools_mode = _tools_enabled_for(drv, quiet)
                while True:
                    ask_kw = {}
                    if str(drv) == "openai" and model_override:
                        ask_kw["model"] = model_override
                    if tools_mode:
                        # M1/M2：模型发起的 tool_calls 由本地工具循环执行并回填，
                        # 只把最终回答记成这一轮 turn；中间过程进 trace，不写 ctx。
                        _res = _run_tool_loop(
                            run_store, name, drv, send_text,
                            model=str(ask_kw.get("model") or ""),
                            timeout=timeout, on_progress=on_progress,
                            should_stop=ev["stop"].is_set,
                            ev_stop=ev["stop"], start_ts=started, ad=ad)
                        _usage = _res.get("usage")
                        _extra = {}
                        if _res.get("ok"):
                            turn = Turn(
                                id="", agent=name, prompt=text,
                                output=_res.get("content") or "", status="ok",
                                started_at=time.strftime("%Y-%m-%dT%H:%M:%S",
                                                         time.localtime(started)),
                                ended_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
                                duration_ms=int((time.time() - started) * 1000),
                                raw_ref="", extra=_extra, usage=_usage,
                                finish_reason=_res.get("finish_reason") or "stop",
                            )
                        else:
                            turn = Turn(
                                id="", agent=name, prompt=text, output="",
                                status=_res.get("status") or "error",
                                started_at=time.strftime("%Y-%m-%dT%H:%M:%S",
                                                         time.localtime(started)),
                                ended_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
                                duration_ms=int((time.time() - started) * 1000),
                                raw_ref="",
                                extra={"reason": _res.get("reason") or ""},
                                usage=_usage,
                                error_kind=_res.get("error_kind") or "server_error",
                                layer=_res.get("layer") or "upstream",
                            )
                        if _res.get("request_id"):
                            turn.extra["request_id"] = _res["request_id"]
                        if _res.get("model"):
                            turn.extra["model"] = _res["model"]
                        if _res.get("trace"):
                            turn.extra["tool_trace"] = _tool_trace_payload(_res["trace"])
                    else:
                        turn = ad.ask(send_text, timeout=timeout,
                                      on_progress=on_progress,
                                      should_stop=ev["stop"].is_set, **ask_kw)
                    # S1：无空成功；适配器漏判时兜底（尤其 200 空 content）
                    if (turn is not None and turn.status == "ok"
                            and not str(turn.output or "").strip()):
                        turn.status = "error"
                        turn.layer = turn.layer or "upstream"
                        turn.error_kind = turn.error_kind or "server_error"
                        turn.extra["reason"] = (turn.extra.get("reason")
                                                or "上游返回空内容")
                    if turn is None or turn.status in ("ok", "interrupted"):
                        break
                    if tools_mode and turn.extra.get("tool_trace"):
                        # 工具可能已经产生副作用（写入/执行命令）：不自动重发整轮，
                        # 否则同一工具会被重复执行。直接交给人决定是否重试。
                        fail_attempt = 3
                        attempt = 3
                        break
                    layer_ = str(getattr(turn, "layer", "") or "").strip() or \
                        layer_of(turn.status, str(turn.extra.get("reason") or ""))
                    kind_ = str(getattr(turn, "error_kind", "") or "").strip() or \
                        error_kind_of(turn.status, str(turn.extra.get("reason") or ""))
                    hint_ = decide.plan_safe(layer_, kind_, drv, attempt)
                    action_ = hint_.get("action")
                    if action_ == "retry" and turn.status != "ok":
                        msg_ = str(hint_.get("message") or "正在重试…")
                        fail_attempt = attempt + 1
                        set_phase(msg_)
                        if (str(drv).startswith("cdp")
                                and layer_ == "transport"
                                and kind_ == "client_unavailable"):
                            # A26：client_unavailable 重试前必须先 ready()（可能拉起客户端）
                            try:
                                ok_ready, why_ready = ad.ready()
                            except Exception as exc_:
                                ok_ready, why_ready = False, str(exc_)
                            if not ok_ready:
                                turn.extra["reason"] = (
                                    f"客户端拉不起来：{why_ready or '未知'}")
                                break
                            if not _sleep_stoppable(0.5, ev["stop"].is_set):
                                turn = Turn(
                                    id="", agent=name, prompt=text, output="",
                                    status="interrupted",
                                    started_at=time.strftime("%Y-%m-%dT%H:%M:%S",
                                                             time.localtime(t0)),
                                    ended_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
                                    duration_ms=int((time.time() - started) * 1000),
                                    raw_ref="", extra={"reason": "用户停止"},
                                    error_kind="cancelled", layer="user",
                                )
                                break
                            attempt += 1
                            continue
                        wait_s = _retry_delay(layer_, kind_, attempt)
                        if not _sleep_stoppable(wait_s, ev["stop"].is_set):
                            turn = Turn(
                                id="", agent=name, prompt=text, output="",
                                status="interrupted",
                                started_at=time.strftime("%Y-%m-%dT%H:%M:%S",
                                                         time.localtime(t0)),
                                ended_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
                                duration_ms=int((time.time() - started) * 1000),
                                raw_ref="", extra={"reason": "用户停止"},
                                error_kind="cancelled", layer="user",
                            )
                            break
                        attempt += 1
                        continue
                    if action_ == "recover" and turn.status != "ok":
                        # §5.6：CDP 补抓先救回来。只 fetch，不重发。
                        msg_ = str(hint_.get("message")
                                   or "没抓到回答，正在重新读取页面…（最多 8 秒）")
                        set_phase(msg_)
                        out_ = ""
                        try:
                            ad_ = ad
                            can_ = (getattr(ad_, "can_recover", True)
                                    and callable(getattr(ad_, "fetch", None))
                                    and getattr(ad_, "has_sessions", True))
                            sid_ = (self._bound_sid(run_store, name)
                                    if run_store is not None else "")
                            if can_ and sid_:
                                cur_ = str(ad_.current_session() or "")
                                can_ = cur_ == sid_
                            if can_:
                                prior_ = []
                                if run_store is not None:
                                    for it_ in RunStore.load_turns(
                                            run_store.root, run_store.run_id):
                                        if it_.get("agent") == name:
                                            prior_.append(it_.get("prompt") or "")
                                out_ = ad_.fetch(text, prior_prompts=prior_) or ""
                            if out_:
                                out_ = relay.strip_guard(out_)
                        except Exception:
                            out_ = ""
                        if out_:
                            extra_ = dict(turn.extra or {})
                            orig_reason_ = str(extra_.get("reason") or "")
                            extra_.update({
                                "len": len(out_), "reason": "",
                                "recovered": True,
                                "recovered_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                "original_status": turn.status,
                                "original_reason": orig_reason_,
                            })
                            extra_.pop("incomplete", None)
                            turn.output = out_
                            turn.status = "ok"
                            turn.extra = extra_
                            break
                        # 4b：还是没读到 → attempt+1 再问 plan()
                        fail_attempt = attempt + 1
                        attempt += 1
                        break
                    fail_attempt = attempt
                    break
                # §5.5：turn.prompt 统一还原成这一轮的原始输入（quiet 也一样）
                if turn is not None:
                    turn.prompt = text
                if not quiet:
                    turn.extra["auto_prompt"] = True
                    if bridge:
                        turn.extra["bridge"] = True
                    handoff = automode.parse_marker(turn.output)
                    if handoff:
                        turn.extra["handoff"] = {"kind": handoff[0], "detail": handoff[1]}
                    # 剥离与 parse 成败解耦：默认注入下无条件剥离，转发文本绝不含标记
                    turn.output = automode.strip_marker(turn.output)
                    turn.output = relay.strip_guard(turn.output)
                    turn.extra["len"] = len(turn.output)
            except Exception as exc:
                _reason = str(exc) or "adapter_error"
                turn = Turn(
                    id="", agent=name, prompt=text, output="", status="error",
                    started_at=time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t0)),
                    ended_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
                    duration_ms=int((time.time() - t0) * 1000),
                    raw_ref="", extra={"reason": _reason},
                    # 适配器自己抛出的意外异常：driver 无法分类，按 reason 兜底推断
                    error_kind=error_kind_of("error", _reason),
                    layer=layer_of("error", _reason),
                )
            if persist and turn is not None and run_store is not None:
                if direct:
                    turn.extra["direct"] = True
                    turn.extra["mention"] = name
                target = run_store
                # 先落盘再释放 busy：合并前置把 busy=false 当作“产出已稳定”
                target.save(turn)
                if ctx_mode:
                    _ctx_append_turn(target, name, turn, text, ctx_origin,
                                     drv, quiet, ctx_records, ctx_epoch,
                                     include_user=ctx_include_user)
                if quiet:
                    # 复盘跑在上一场的 store 上，不污染新对话的轮次与说话人
                    with LOCK:
                        if turn.status == "ok":
                            STATE["bound"][name] = {"ok": True, "why": "最近一轮正常"}
                    with open(os.path.join(target.dir, "raw", f"{turn.id}.txt"),
                              "w", encoding="utf-8") as f:
                        f.write(turn.output or "")
                elif independent:
                    # 私聊独立 run：只进自己的 turns/流水，主线轮次与 last_output 不动
                    with LOCK:
                        rec2 = RUNS.get(target.run_id)
                        if rec2 is None:
                            rec2 = _new_run_record(target.run_id, "direct", "running")
                            RUNS[target.run_id] = rec2
                        rec2["turns"].append({
                            "id": turn.id, "agent": name, "status": turn.status,
                            "output": turn.output, "ms": turn.duration_ms,
                            "reason": turn.extra.get("reason", ""),
                            "prompt": text[:600], "usage": turn.usage,
                            "tool_trace": turn.extra.get("tool_trace") or [],
                        })
                        if turn.status == "ok":
                            rec2["last_output"] = turn.output
                            rec2["status"] = f"@{name} 私聊完成"
                            rec2["fail_hint"] = None
                            STATE["bound"][name] = {"ok": True, "why": "最近一轮正常"}
                        elif turn.status == "interrupted":
                            rec2["status"] = f"@{name} 已停止"
                            rec2["fail_hint"] = None
                        else:
                            rec2["status"] = (f"@{name} {turn.status}："
                                              f"{turn.extra.get('reason','')}")
                            layer = str(getattr(turn, "layer", "") or "").strip() or \
                                layer_of(turn.status, str(turn.extra.get("reason") or ""))
                            kind = str(getattr(turn, "error_kind", "") or "").strip() or \
                                error_kind_of(turn.status, str(turn.extra.get("reason") or ""))
                            attempt = max(fail_attempt,
                                          self._fail_attempt_locked(name, layer, kind))
                            hint = self._fail_hint(turn, drv, attempt=attempt)
                            rec2["fail_hint"] = dict(
                                hint, agent=name,
                                turn_id=turn.id or "",
                                reason=str(turn.extra.get("reason") or ""))
                    with open(os.path.join(target.dir, "raw", f"{turn.id}.txt"),
                              "w", encoding="utf-8") as f:
                        f.write(turn.output or "")
                else:
                    with LOCK:
                        STATE["turns"].append({
                            "id": turn.id, "agent": name, "status": turn.status,
                            "output": turn.output, "ms": turn.duration_ms,
                            "reason": turn.extra.get("reason", ""),
                            "prompt": text[:600], "usage": turn.usage,
                            "tool_trace": turn.extra.get("tool_trace") or [],
                            "direct": bool(direct),
                            "bridge": bool(bridge),
                            # V6：判停 votes 从这条推导（非 ok 轮为 None，不覆盖上次表态）
                            "handoff": turn.extra.get("handoff") or None,
                        })
                        # 指示灯只表示连接可用性：成功一轮能证明连接正常；
                        # 超时/生成失败不代表断联，不要把指示器染红。
                        if turn.status == "ok":
                            STATE["bound"][name] = {"ok": True, "why": "最近一轮正常"}
                            STATE["last_output"] = turn.output
                            STATE["speaker"] = relay.other(name)
                            STATE["status"] = (
                                f"第 {len(STATE['turns'])} 轮完成，轮到 {STATE['speaker']}")
                            # 成功即清该 lane 的连续失败计数（§5.3）
                            if isinstance(STATE.get("auto_fail"), dict):
                                STATE["auto_fail"].pop(name, None)
                            STATE["fail_hint"] = None
                        elif turn.status == "interrupted":
                            STATE["status"] = f"{name} 已停止"
                            STATE["fail_hint"] = None
                        else:
                            # 失败不是内容，是状态（§5.5）：文案走 plan()，别只甩 reason
                            layer = str(getattr(turn, "layer", "") or "").strip() or \
                                layer_of(turn.status, str(turn.extra.get("reason") or ""))
                            kind = str(getattr(turn, "error_kind", "") or "").strip() or \
                                error_kind_of(turn.status, str(turn.extra.get("reason") or ""))
                            attempt = max(fail_attempt,
                                          self._fail_attempt_locked(name, layer, kind))
                            hint = self._fail_hint(turn, drv, attempt=attempt)
                            STATE["fail_hint"] = dict(
                                hint, agent=name,
                                turn_id=turn.id or "",
                                reason=str(turn.extra.get("reason") or ""))
                            STATE["status"] = (f"{name} 失败：{hint['message']}"
                                               if hint.get("visible")
                                               else f"{name} 已停止")
                    _sync_active()
                    with open(os.path.join(target.dir, "raw", f"{turn.id}.txt"),
                              "w", encoding="utf-8") as f:
                        f.write(turn.output or "")
                # 再折也装不下：fail_hint 不再渲染 fold_now（只留换模型）
                if (turn.status != "ok"
                        and str(getattr(turn, "error_kind", "")) == "too_long"
                        and str(drv) == "openai" and not quiet):
                    self._prune_fold_hint(target.run_id, name)
        finally:
            with LOCK:
                if independent:
                    rec = RUNS.get(run_store.run_id) if run_store is not None else None
                    if rec is not None:
                        rec.update({"busy": False, "busy_agent": None,
                                    "busy_since": None, "progress": None,
                                    "stopping": False})
                        lane_rec = (rec.get("lanes") or {}).get(name)
                        if lane_rec is not None:
                            lane_rec["busy"] = False
                else:
                    STATE["busy"] = False
                    STATE["busy_agent"] = None
                    STATE["busy_since"] = None
                    STATE["progress"] = None
                    STATE["stopping"] = False
            if active_counted and run_store is not None:
                _release_run_active(run_store.run_id)
            _sync_active()
            if _drv_lock is not None:
                _drv_lock.release()
        if turn is not None and persist and not quiet and not direct and not bridge:
            with LOCK:
                auto_now = bool(STATE["auto"])
            if auto_now:
                self._auto_after(turn, handoff)
        return turn

    def _auto_stop(self, reason, detail=""):
        with LOCK:
            STATE["auto"] = False
            STATE["auto_stop"] = {
                "reason": reason,
                "detail": (detail or "").strip()[:400],
                "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            tip = f"自动模式已停：{reason}"
            if STATE["auto_stop"]["detail"]:
                tip += f"（{STATE['auto_stop']['detail']}）"
            STATE["status"] = tip
        auto_beep()

    def _auto_log(self, turn, lane, vote, detail, rounds):
        with LOCK:
            rid = STATE.get("run_id") or ""
        RunStore.append_auto_log(ROOT, rid, {
            "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "lane": lane, "vote": vote, "detail": (detail or "")[:200],
            "round": rounds, "turn_id": getattr(turn, "id", ""),
        })

    def _auto_votes(self, lane, current):
        """最近表态：每 lane 取最近一条带 handoff 的 turn；当前轮优先。"""
        votes = {}
        with LOCK:
            turns = list(STATE["turns"])
        for t in reversed(turns):
            a = t.get("agent")
            if a not in LANE_NAMES or a in votes:
                continue
            h = t.get("handoff")
            if h:
                votes[a] = {"kind": h.get("kind") or "",
                            "detail": h.get("detail") or ""}
            if len(votes) == len(LANE_NAMES):
                break
        if current and current[0]:
            votes[lane] = {"kind": current[0], "detail": current[1] or ""}
        return votes

    def _auto_after_fail(self, turn, lane, rounds):
        """非 ok 轮的处置：计数 → 达到该层上限才停自动接力（§5.3 / A20）。

        - `cancelled`（layer=user）不计入：用户自己停的，不是故障。
        - 熔断计数按 lane 独立，同一层错误连续累计；换层或换 kind 就重开。
        - `turn.layer` 缺失时用 `layer_of()` 兜底推断。
        """
        layer = str(getattr(turn, "layer", "") or "").strip()
        kind = str(getattr(turn, "error_kind", "") or "").strip() or \
            error_kind_of(turn.status, str(turn.extra.get("reason") or ""))
        if not layer:
            layer = layer_of(turn.status, str(turn.extra.get("reason") or ""))
        limit = decide.breaker_limit(layer, kind)
        # layer=user（cancelled）不计入熔断：不写计数、不停接力（§5.3）
        if limit <= 0:
            self._auto_log(turn, lane, "skip", f"{layer}/{kind} 不计熔断", rounds)
            return
        with LOCK:
            fails = STATE.get("auto_fail")
            if not isinstance(fails, dict):
                fails = STATE["auto_fail"] = {}
            rec = fails.get(lane) or {}
            if rec.get("layer") == layer and rec.get("kind") == kind:
                n = int(rec.get("n") or 0) + 1
            else:
                n = 1
            fails[lane] = {"layer": layer, "kind": kind, "n": n}
        if n < limit:
            self._auto_log(turn, lane, "retry",
                           f"{layer}/{kind} 连续 {n} 轮（上限 {limit}）", rounds)
            return
        reason = f"{layer}/{kind} 连续 {n} 轮（上限 {limit}）"
        self._auto_log(turn, lane, "stop", reason, rounds)
        self._auto_stop(reason, str(turn.extra.get("reason") or ""))

    def _fail_hint(self, turn, driver="", attempt=None):
        """把失败翻译成前端可渲染的处置建议（§5.3 / A30）。

        返回 `plan()` 的五个键，另加 `layer`/`kind` 便于排查。

        `attempt` 由调用方在**已持有 LOCK** 时算好传入（主线失败分支就在
        `with LOCK:` 里）；不传时才自己加锁读 `STATE["auto_fail"]`。
        """
        layer = str(getattr(turn, "layer", "") or "").strip()
        kind = str(getattr(turn, "error_kind", "") or "").strip()
        reason = str(turn.extra.get("reason") or "")
        if not layer:
            layer = layer_of(turn.status, reason)
        if not kind:
            kind = error_kind_of(turn.status, reason)
        if attempt is None:
            with LOCK:
                fails = STATE.get("auto_fail")
                rec = (fails or {}).get(turn.agent) or {}
                attempt = int(rec.get("n") or 0)
                if rec.get("layer") != layer or rec.get("kind") != kind:
                    attempt = 0
        hint = decide.plan_safe(layer, kind, driver, attempt)
        if (str(getattr(turn, "agent", "") or "") == "workbuddy"
                and str(driver) == "openai" and layer == "transport"
                and hint.get("visible")
                and str(hint.get("action")) == "ask_user"):
            btns = list(hint.get("buttons") or [])
            if not any(b.get("id") == "switch_desktop" for b in btns):
                btns.insert(0, {"id": "switch_desktop",
                                "label": decide.BUTTONS["switch_desktop"]})
                hint = dict(hint, buttons=btns)
        if kind == "too_long":
            try:
                chars = int((getattr(turn, "usage", None) or {}).get("prompt_chars") or 0)
            except (TypeError, ValueError):
                chars = 0
            if chars:
                hint = dict(hint, message=f"{hint.get('message', '')}（本轮 {chars:,} 字）")
        return dict(hint, layer=layer, kind=kind)

    def _fail_attempt_locked(self, lane, layer, kind):
        """调用方必须已持有 LOCK：本 lane 上同层同类错误已连续几次。"""
        fails = STATE.get("auto_fail")
        rec = (fails or {}).get(lane) or {}
        if rec.get("layer") != layer or rec.get("kind") != kind:
            return 0
        return int(rec.get("n") or 0)

    def _auto_after(self, turn, handoff):
        """V2 判停：两边最近都表态 boss 才停；agree 仍要连续两次。"""
        with LOCK:
            if not STATE["auto"]:
                return
            lane = turn.agent
            rounds = int(STATE["auto_rounds"])
            max_rounds = int(STATE["auto_max"] or automode.AUTO_MAX)
        if turn.status != "ok":
            # v2.3：失败不再一律停接力，按 layer 分级熔断（§5.3 / A20）
            self._auto_after_fail(turn, lane, rounds)
            return
        with LOCK:
            rounds += 1
            STATE["auto_rounds"] = rounds
        auto_prompt = bool(turn.extra.get("auto_prompt"))
        decision = handoff or (automode.fallback_stop(turn.output)
                               if auto_prompt else None)
        # votes 只认 handoff：本轮没标记就保持该 lane 上次表态，不猜（SPEC 3.4.1）
        votes = self._auto_votes(lane, handoff)
        both_boss = (len(votes) == len(LANE_NAMES)
                     and all(v.get("kind") == "boss" for v in votes.values()))
        if both_boss:
            detail = "；".join(
                f"{relay.PERSONA_NAME.get(l, l)}：{votes[l].get('detail') or '等老板'}"
                for l in LANE_NAMES)
            self._auto_log(turn, lane, "boss", detail, rounds)
            self._auto_stop("双方都需要你定", detail)
            return
        kind = decision[0] if decision else ""
        if kind == "agree":
            with LOCK:
                if not STATE["auto"]:
                    return
                STATE["auto_sign"] = int(STATE["auto_sign"] or 0) + 1
                sign = STATE["auto_sign"]
            if sign >= 2:
                self._auto_log(turn, lane, "agree", decision[1], rounds)
                self._auto_stop("双方一致", decision[1])
                return
        else:
            with LOCK:
                STATE["auto_sign"] = 0
        self._auto_log(turn, lane, kind or "none",
                       (decision[1] if decision else ""), rounds)
        if rounds >= max_rounds:
            self._auto_stop(f"达到 {max_rounds} 轮上限")
            return
        with LOCK:
            if not STATE["auto"]:
                return
            rid = STATE.get("run_id") or ""
        _queue_next({"interject": "", "bind": {}, "auto": True, "run_id": rid})

    def _set_fail_hint_for(self, rid, name, hint, tid=""):
        with LOCK:
            if STATE.get("run_id") == rid:
                STATE["fail_hint"] = hint
                if hint and hint.get("visible"):
                    STATE["status"] = f"{name} 失败：{hint.get('message','')}"
            rec = RUNS.get(rid)
            if rec is not None:
                rec["fail_hint"] = hint
        _sync_active()

    def _prune_fold_hint(self, rid, name, tid=""):
        """没有可折前文时，把 fail_hint 里的 fold_now 按钮摘掉（只留 switch_model）。"""
        store = self.store if (self.store is not None
                               and self.store.run_id == rid) else RunStore(ROOT, run_id=rid)
        try:
            records, _ = ctx.load_run(store.dir, ctx.slot_of(name))
            can = _fold_plan(records) is not None
        except Exception:
            can = False
        if can:
            return
        with LOCK:
            h = None
            if STATE.get("run_id") == rid:
                h = STATE.get("fail_hint")
            if h is None:
                rec = RUNS.get(rid) or {}
                h = rec.get("fail_hint")
            if not isinstance(h, dict):
                return
            h = dict(h)
            btns = [b for b in (h.get("buttons") or []) if b.get("id") != "fold_now"]
            h["buttons"] = btns
            if "压缩" in str(h.get("message") or "") and "换模型" not in str(h.get("message") or ""):
                h["message"] = str(h.get("message") or "") + "（已无可再折的前文，只能换模型）"
            if STATE.get("run_id") == rid:
                STATE["fail_hint"] = h
            rec = RUNS.get(rid)
            if rec is not None:
                rec["fail_hint"] = h
        _sync_active()

    def on_fold(self, payload):
        """§4.6 R3：用户点「压缩前文并继续」→ 摘要一次最早一段 → 写 fold → 重发本轮。"""
        rid = str((payload or {}).get("run_id") or "")
        tid = str((payload or {}).get("tid") or "")
        if not rid or not tid:
            return
        store = (self.store if (self.store is not None
                                and self.store.run_id == rid)
                 else RunStore(ROOT, run_id=rid))
        try:
            with open(store.turn_path(tid), encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            return
        name = str(raw.get("agent") or "")
        if name not in LANE_NAMES:
            return
        driver = self._bound_driver(store, name)
        if driver != "openai":
            return
        prompt_text = str(raw.get("prompt") or "")
        direct = bool((raw.get("extra") or {}).get("direct"))
        slot = ctx.slot_of(name)
        records, _ = ctx.load_run(store.dir, slot)
        try:
            trigger = int((raw.get("usage") or {}).get("prompt_chars") or 0)
        except (TypeError, ValueError):
            trigger = 0
        plan = _fold_plan(records, trigger_chars=trigger)
        if not plan:
            msg_ = f"{name} 只剩最近 4 轮，已无可再折的前文，只能换模型"
            with LOCK:
                if STATE.get("run_id") == rid:
                    STATE["status"] = msg_
                rec = RUNS.get(rid)
                if rec is not None:
                    rec["status"] = msg_
            self._prune_fold_hint(rid, name, tid)
            return
        # 独立的摘要调用：不带 persona / role_guard / auto_guard
        prompt = _fold_prompt(plan["records"])
        summary = ""
        sturn = None
        try:
            ad = self._ad(name, driver)
            sturn = ad.ask(prompt, timeout=0)
            if sturn is not None and sturn.status == "ok":
                summary = str(sturn.output or "").strip()
            reason = ("" if summary else
                      str((getattr(sturn, "extra", None) or {}).get("reason")
                          or getattr(sturn, "error_kind", "") or "摘要调用失败"))
        except Exception as exc:
            reason = str(exc)
        if not summary:
            # 失败：不写 fold，不重发本轮（避免二次收费）；报 upstream 层错误
            kind = str(getattr(sturn, "error_kind", "") or "server_error") if sturn else "server_error"
            hint = decide.plan_safe("upstream", kind, "openai", 3)
            hint = dict(hint, layer="upstream", kind=kind, agent=name,
                        turn_id=tid, reason=reason, attempt=3,
                        message="压缩前文失败：" + str(hint.get("message") or reason))
            self._set_fail_hint_for(rid, name, hint, tid)
            with LOCK:
                if STATE.get("run_id") == rid:
                    STATE["status"] = f"{name} 压缩前文失败：{reason}"
                rec = RUNS.get(rid)
                if rec is not None:
                    rec["status"] = f"{name} 压缩前文失败：{reason}"
            return
        block = ctx.next_block(records)
        fold = ctx.make_fold(block=block, start=plan["start"], end=plan["end"],
                             summary=summary, epoch=plan["epoch"])
        fold["extra"] = {"fold_reason": "too_long"}
        try:
            ctx.append_ctx(store.dir, slot, [fold])
        except Exception as exc:
            with LOCK:
                if STATE.get("run_id") == rid:
                    STATE["status"] = f"{name} 压缩前文失败：{exc}"
            return
        with LOCK:
            if STATE.get("run_id") == rid:
                STATE["status"] = f"已折叠 {plan['start']}–{plan['end']}，正在重发本轮…"
            rec = RUNS.get(rid)
            if rec is not None:
                rec["status"] = STATE["status"] if STATE.get("run_id") == rid else                     f"已折叠 {plan['start']}–{plan['end']}，正在重发本轮…"
        # 视图已变短；重发本轮（user 原文已在 ctx 里，不重复追加）
        turn = self._ask_now(name, prompt_text, direct=direct, store=store,
                             resend=True)
        # 折后仍 too_long 且已无可折段：摘掉 fold_now 按钮
        if turn is not None and turn.status != "ok" and \
                str(getattr(turn, "error_kind", "")) == "too_long":
            self._prune_fold_hint(rid, name, tid)

    def on_resend(self, payload):
        """§5.7：openai 失败轮的 retry_turn —— 真的重新 POST（复用已写进 ctx 的 user）。

        调用方已把原 prompt 读自 turns/<id>.json；这里再读一次确保口径一致。
        """
        rid = str((payload or {}).get("run_id") or "")
        tid = str((payload or {}).get("tid") or "")
        if not rid or not tid:
            return
        store = (self.store if (self.store is not None
                                and self.store.run_id == rid)
                 else RunStore(ROOT, run_id=rid))
        try:
            with open(store.turn_path(tid), encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            return
        name = str(raw.get("agent") or "")
        if name not in LANE_NAMES:
            return
        driver = self._bound_driver(store, name)
        if driver != "openai":
            return
        text = str(raw.get("prompt") or "")
        if not text.strip():
            return
        direct = bool((raw.get("extra") or {}).get("direct"))
        model = str((payload or {}).get("model") or "").strip()
        try:
            self._ask_now(name, text, direct=direct, store=store, resend=True,
                          model_override=model)
        except Exception:
            pass

    def on_recover(self, payload):
        """补抓：回合因“没抓到文本”超时后，从页面把已有的回答取回来写回记录。

        §5.6：当前 run 与历史 run 都能补抓；成功则清掉该 run 的失败提示，
        失败则按 `attempt+1` 重新问一次 `plan()`（得到 ask_user + 按钮）。
        """
        rid, tid = str(payload.get("run_id") or ""), str(payload.get("tid") or "")
        if not rid or not tid:
            return
        store = RunStore(ROOT, run_id=rid)
        path = store.turn_path(tid)
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            return
        name = str(raw.get("agent") or "")
        if name not in LANE_NAMES:
            return
        if not _turn_recoverable(raw):
            return
        driver = self._bound_driver(store, name)

        def retry_hint(attempt):
            """把这条失败回合按新的 attempt 重新翻译成提示，写回 STATE/RUNS。"""
            reason_txt = str((raw.get("extra") or {}).get("reason") or "")
            layer = str(raw.get("layer") or "").strip() or \
                layer_of(str(raw.get("status") or ""), reason_txt)
            kind = str(raw.get("error_kind") or "").strip() or \
                error_kind_of(str(raw.get("status") or ""), reason_txt)
            hint = decide.plan_safe(layer, kind, driver, attempt)
            hint = dict(hint, layer=layer, kind=kind, agent=name, turn_id=tid,
                        reason=reason_txt, attempt=attempt)
            with LOCK:
                if STATE.get("run_id") == rid:
                    STATE["fail_hint"] = hint
                    if hint.get("visible"):
                        STATE["status"] = f"{name} 失败：{hint['message']}"
                rec = RUNS.get(rid)
                if rec is not None:
                    rec["fail_hint"] = hint
            _sync_active()


        try:
            ad = self._ad(name, driver)
            # 补抓是 CDP 专属能力：能力声明说不行就直接放弃，不靠 hasattr 现判
            if not getattr(ad, "can_recover", True):
                retry_hint(1)
                return
            fetch = getattr(ad, "fetch", None)
            if not callable(fetch):
                retry_hint(1)
                return
            if not getattr(ad, "has_sessions", True):
                retry_hint(1)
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
                    retry_hint(1)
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
        if out:
            out = relay.strip_guard(out)
        if not out:
            with LOCK:
                if STATE["run_id"] == rid:
                    STATE["status"] = f"{tid} 暂未抓到，稍后重试"
            retry_hint(1)
            return
        extra = dict(raw.get("extra") or {})
        reason = str(extra.get("reason") or "")
        extra.update({
            "len": len(out),
            "reason": "",
            "recovered": True,
            "recovered_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "original_status": str(raw.get("status") or ""),
            "original_reason": reason,
        })
        extra.pop("incomplete", None)
        with LOCK:
            LANE_PATCH[name] = LANE_PATCH.get(name, 0) + 1
        try:
            store.patch_turn(tid, output=out, status="ok", extra=extra)
            store.rebuild_transcript()
        except Exception:
            # 冻结快照等拒绝补抓：退化成「补抓失败」提示，不抛给线程
            with LOCK:
                LANE_PATCH[name] = max(0, LANE_PATCH.get(name, 0) - 1)
            retry_hint(1)
            return
        finally:
            with LOCK:
                LANE_PATCH[name] = max(0, LANE_PATCH.get(name, 0) - 1)
        try:
            with open(os.path.join(store.dir, "raw", f"{tid}.txt"),
                      "w", encoding="utf-8") as f:
                f.write(out)
        except Exception:
            pass
        with LOCK:
            rec = RUNS.get(rid)
            if rec is not None:
                rec["fail_hint"] = None
                arr2 = rec.get("turns")
                if not isinstance(arr2, list):
                    arr2 = rec["turns"] = []
                idx2 = next((i for i, x in enumerate(arr2) if x.get("id") == tid), -1)
                if idx2 >= 0:
                    arr2[idx2].update({"status": "ok", "output": out, "reason": ""})
                else:
                    arr2.append({"id": tid, "agent": name, "status": "ok",
                                 "output": out, "ms": 0, "reason": "",
                                 "prompt": str(raw.get("prompt") or "")[:600]})
            if STATE["run_id"] == rid:
                arr = STATE["turns"]
                idx = next((i for i, x in enumerate(arr) if x.get("id") == tid), -1)
                if idx >= 0:
                    arr[idx].update({"status": "ok", "output": out, "reason": ""})
                STATE["fail_hint"] = None
                if isinstance(STATE.get("auto_fail"), dict):
                    STATE["auto_fail"].pop(name, None)
                STATE["status"] = f"已自动补抓 {tid}（{len(out)} 字）"
                # 补的是最后一轮：接着往下轮，否则下一条会拿旧话重发
                if idx >= 0 and idx == len(arr) - 1:
                    STATE["last_output"] = out
                    STATE["speaker"] = relay.other(name)
                    STATE["status"] = f"已自动补抓 {tid}，轮到 {STATE['speaker']}"
        _sync_active()

    # ---------- W8：分叉 / 合并 ----------
    @staticmethod
    def _child_bind(parent, lane):
        if parent is None:
            return "", "", ""
        for item in load_bind(parent.dir)["lanes"]:
            if item["lane"] == lane:
                return (item.get("session_id") or "", item.get("title") or "",
                        item.get("driver") or "")
        return "", "", ""

    @staticmethod
    def _new_child(parent, lane, task, fork_seq):
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        child = RunStore(ROOT)
        meta = RunMeta(run_id=child.run_id, kind="direct", parent_id=parent.run_id,
                       fork_seq=fork_seq, origin_lane=lane, state="running",
                       topic=(task or "")[:120], created_at=now, updated_at=now)
        meta.save(child.dir)
        child.meta = meta
        sid, title, drv = Worker._child_bind(parent, lane)
        child.bind({
            "topic": meta.topic, "at": now, "ts": int(time.time()),
            "lanes": [{"lane": lane, "driver": drv, "session_id": sid,
                       "title": title}],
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
        # 原子分叉：fork_seq 由 run 写线程的同一计数器 reserve()，不再读 parent.n
        w = _writer_for(parent.dir)
        made = []

        def do_fork():
            seq = w.store._next_seq()
            try:
                cd = self._new_child(parent, "doubao", a, seq)
                made.append(cd)
                cw = self._new_child(parent, "workbuddy", b, seq)
                made.append(cw)
                # 老板分叉时说的话也要进各自的对话，UI 才能在右侧气泡里显示提问
                self._host_turn(a, store=cd, echo=False)
                self._host_turn(b, store=cw, echo=False)
                rec = w.store._write_turn_local({
                    "kind": "fork", "lane": "host", "agent": "host", "status": "ok",
                    "output": f"分叉：豆包「{a[:40]}」/ WB「{b[:40]}」",
                    "fork_ref": [cd.run_id, cw.run_id],
                }, "frozen", seq)
                if rec.get("seq") != seq:
                    raise RuntimeError("fork_seq 与分叉点不一致")
                return cd, cw
            except Exception:
                for c in made:
                    shutil.rmtree(c.dir, ignore_errors=True)
                    with LOCK:
                        RUNS.pop(c.run_id, None)
                w.store.n -= 1        # 未写盘，归还这个序号
                raise

        try:
            cd, cw = w.submit(do_fork)
        except Exception as e:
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
        # 两条 lane 各自常驻线程并发执行，不再由单 Worker 串行
        self._enqueue_ask("doubao", a, store=cd, direct=True)
        self._enqueue_ask("workbuddy", b, store=cw, direct=True)
        self.set_status("已分叉，两条 lane 并行执行…")

    @staticmethod
    def _anon_text(snapshots: dict) -> str:
        """总结 prompt 专用：甲/乙匿名，绝不出现 lane 名。"""
        labels = {"doubao": "甲", "workbuddy": "乙"}
        parts = []
        for lane in ("doubao", "workbuddy"):
            path = snapshots.get(lane)
            turns = []
            if path and os.path.isfile(path):
                turns = verify_snapshot(path).get("turns") or []
            body = "\n\n".join((t.get("output") or "").strip() for t in turns).strip()
            parts.append(f"【{labels[lane]}的产出】\n{body or '（无产出）'}")
        return "\n\n".join(parts)

    def _summary_prompt(self, snapshots) -> str:
        return (
            "你要为一次分叉合并写一段工作总结。两份产出分属两个作者，"
            "你不知道哪份是你写的，不要猜测作者身份。\n"
            "不要继续原任务，不要改写产出。\n\n"
            + self._anon_text(snapshots)
            + "\n\n请输出三部分：\n"
            "1. 分歧清单：甲和乙在哪里不同（没有就写“无明显分歧”）\n"
            "2. 结论：两份产出各自成立了什么\n"
            "3. 下一步建议；若判断无需继续，明确写“本次任务已完成，如需其他任务请另外安排”\n\n"
            "最后单独输出一个 ```json 代码块（不要在代码块外重复 JSON）：\n"
            '{"produced": [{"path": "D:/..."}], '
            '"diffs": [{"point": "…", "a": "…", "b": "…"}], '
            '"next": {"done": false, "suggestion": "…"}}\n'
            "produced 只列两份产出里明确写出的文件路径，按原样抄，不要编造。"
        )

    @staticmethod
    def _restore_lanes(text: str) -> str:
        """总结输出里的匿名标签映射回真实 lane（甲=豆包，乙=WB）。"""
        return (text or "").replace("甲", "豆包").replace("乙", "WB")

    @staticmethod
    def _produced_item(path, *, name="", typ="", source="model"):
        p = str(path or "").strip().strip('"\'')
        base = os.path.basename(p.replace("\\", "/")) if p else ""
        return {
            "path": p,
            "exists": bool(p) and os.path.isfile(p),
            "name": name or base,
            "type": typ or (os.path.splitext(base)[1].lstrip(".").lower() if base else ""),
            "source": source,
        }

    @staticmethod
    def _regex_produced(text: str) -> list:
        """按行抽 Windows 绝对路径：允许空格，去尾部标点/括号。"""
        out, seen = [], set()
        for line in (text or "").splitlines():
            for m in re.finditer(r"[A-Za-z]:[\\/][^\"\n]+", line):
                p = m.group(0)
                for cut in ("（", "(", "；", ";"):
                    if cut in p:
                        p = p.split(cut, 1)[0]
                p = re.sub(r"\s{2,}", " ", p).strip().rstrip("，。；：、,;:)]}）\"'")
                if not p or p in seen:
                    continue
                seen.add(p)
                out.append(Worker._produced_item(p, source="regex"))
        return out

    @classmethod
    def _parse_summary(cls, text: str, snapshots: dict):
        """三态：正常 JSON / JSON 坏但有正文 / 完全没正文。

        返回 (正文, summary 结构)。后两态都必须能写 merge 记录。
        """
        raw = (text or "").strip()
        if not raw:
            return cls._merge_summary(snapshots), {
                "fallback": True, "produced": [], "diffs": [],
                "next": {"done": False, "suggestion": "总结生成失败，请查看两侧原始产出。"},
            }
        data = None
        body = raw
        m = re.search(r"```json\s*(.*?)```", raw, re.S | re.I)
        if m:
            try:
                data = json.loads(m.group(1))
            except Exception:
                data = None
            if data is not None:
                body = (raw[:m.start()] + raw[m.end():]).strip()
        if data is None:
            i, j = raw.find("{"), raw.rfind("}")
            if i >= 0 and j > i:
                try:
                    data = json.loads(raw[i:j + 1])
                except Exception:
                    data = None
                if data is not None:
                    body = (raw[:i] + raw[j + 1:]).strip()
        produced = []
        diffs = []
        nxt = {"done": False, "suggestion": ""}
        if isinstance(data, dict):
            for it in (data.get("produced") or []):
                if not isinstance(it, dict):
                    it = {"path": it}
                if str(it.get("path") or "").strip():
                    produced.append(cls._produced_item(
                        it.get("path"), name=str(it.get("name") or ""),
                        typ=str(it.get("type") or ""), source="model"))
            for it in (data.get("diffs") or []):
                if isinstance(it, dict):
                    diffs.append({"point": str(it.get("point") or ""),
                                  "a": str(it.get("a") or ""),
                                  "b": str(it.get("b") or "")})
            if isinstance(data.get("next"), dict):
                nxt = {"done": bool(data["next"].get("done")),
                       "suggestion": str(data["next"].get("suggestion") or "")}
        if not produced:
            produced = cls._regex_produced(raw)
        if not body:
            body = raw
        return body, {"fallback": False, "produced": produced,
                      "diffs": diffs, "next": nxt}

    @staticmethod
    def _merge_summary(snapshots: dict) -> str:
        parts = ["合并：两侧产出已冻结（总结生成失败，以下为原始产出摘录）。"]
        for lane in ("doubao", "workbuddy"):
            path = snapshots.get(lane)
            turns = verify_snapshot(path).get("turns") or [] if path else []
            body = "\n\n".join((t.get("output") or "").strip() for t in turns).strip()
            parts.append(f"【{'豆包' if lane == 'doubao' else 'WB'}】\n{body[:1500] or '（无产出）'}")
        return "\n\n".join(parts)

    @staticmethod
    def _freeze_snapshots(parent, children, fork_seq):
        """快照写入父 run 的写线程，与补抓/结构记录同一 FIFO。"""
        w = _writer_for(parent.dir)

        def do():
            out = {}
            for lane, cid in children.items():
                path = os.path.join(w.store.dir, "snapshots",
                                    f"{fork_seq:04d}-{lane}.json")
                if os.path.isfile(path):
                    verify_snapshot(path)
                else:
                    child = RunStore(ROOT, run_id=cid)
                    path = w.store._write_snapshot_local(
                        fork_seq, lane, child._lane_turns(lane), cid)
                out[lane] = path
            return out

        return w.submit(do)

    @staticmethod
    def _commit_merge(parent, data, summary, next_state, children):
        """merge 记录与 merge turn 共用写线程 reserve 出的同一个 seq。

        正文只进 turn.output，结构只进 merge 记录（SPEC 3.3 单一来源）。
        """
        w = _writer_for(parent.dir)

        def do():
            seq = w.store._next_seq()
            written = False
            try:
                w.store._write_turn_local({
                    "kind": "merge", "lane": "host", "agent": "workbuddy",
                    "status": "ok", "output": summary,
                    "fork_ref": [children["doubao"], children["workbuddy"]],
                }, next_state, seq)
                written = True
                data["merge_seq"] = seq
                w.store._write_merge_local(seq, data)
            except Exception:
                if not written:
                    w.store.n -= 1
                raise
            return seq

        return w.submit(do)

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
        try:
            snapshots = self._freeze_snapshots(parent, children, fork_seq)
        except Exception as e:
            self.set_status(f"快照冻结失败：{e}")
            return
        self.set_status("快照已冻结，小陈正在写总结…")
        turn = None
        try:
            turn = self._ask_sync("workbuddy", self._summary_prompt(snapshots),
                                  quiet=True, persist=False, timeout=180)
        except Exception as e:
            self.set_status(f"总结生成失败，回退拼接：{e}")
        text = turn.output if (turn is not None and turn.status == "ok") else ""
        body, summary = self._parse_summary(text, snapshots)
        # 匿名只在喂 prompt 时成立：写入前把甲/乙映射回真 lane
        body = self._restore_lanes(body)
        summary["diffs"] = [
            {k: self._restore_lanes(v) for k, v in d.items()}
            for d in (summary.get("diffs") or [])
        ]
        nxt = summary.get("next") or {}
        if nxt.get("suggestion"):
            nxt["suggestion"] = self._restore_lanes(nxt["suggestion"])
        data = {
            "fork_seq": fork_seq,
            "parent_id": pid,
            "children": children,
            "snapshots": {lane: os.path.relpath(path, parent.dir)
                          for lane, path in snapshots.items()},
            "summary": summary,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        try:
            seq = self._commit_merge(parent, data, body, "running", children)
        except Exception as e:
            self.set_status(f"合并记录写入失败：{e}")
            return
        for cid in children.values():
            RunStore(ROOT, run_id=cid).set_state("merged")
        with LOCK:
            rec = RUNS.get(pid)
            if rec is not None:
                rec["state"] = "running"
            for cid in children.values():
                cr = RUNS.get(cid)
                if cr is not None:
                    cr["state"] = "merged"
                    cr["busy"] = False
                    for lane in cr["lanes"].values():
                        lane["busy"] = False
                        lane["pending"] = 0
            STATE["turns"].append({
                "id": f"{seq:04d}-host", "agent": "workbuddy", "status": "ok",
                "output": body, "ms": 0, "reason": "", "prompt": "",
                "kind": "merge", "summary": summary,
            })
            STATE["last_output"] = body
            STATE["speaker"] = "doubao"
            STATE["stopping"] = False
        _sync_active()
        self.set_status("合并完成，总结已生成，继续讨论")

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
        if meta.state in ("frozen", "disputed"):  # disputed=旧数据兼容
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


def _local_version(root: str = ROOT) -> str:
    """本机版本：优先读仓库 pyproject.toml，读不到时退回内置版本号。"""
    try:
        import tomllib
        path = os.path.join(root, "pyproject.toml")
        with open(path, "rb") as f:
            ver = str((tomllib.load(f).get("project") or {}).get("version") or "").strip()
        return ver or FALLBACK_VERSION
    except Exception:
        return FALLBACK_VERSION


def _parse_version(v: str) -> tuple:
    """把 v1.2.3 / 1.2.3-beta / 1.2.3-rc.1 归一成 (数字元组, 预发布标记)。

    预发布标记：空/正式 = 0，beta/rc/alpha 等 = 1；用于区分「正式版」与「预发布版」，
    正式版永远大于同数字的预发布版（1.2.3 > 1.2.3-beta），beta 之间按数字比。
    """
    raw = str(v or "").strip().lstrip("vV")
    m = re.match(r"^[0-9]+(?:\.[0-9]+)*", raw)
    nums = tuple(int(x) for x in m.group(0).split(".")) if m else ()
    if m:
        rest = raw[m.end():].strip().lower()
    else:
        rest = raw.lower()
    has_suffix = bool(rest) and not rest.startswith("+")
    pre = 0
    if has_suffix and re.search(r"(alpha|beta|preview|rc|\.dev|[.\-_]?pre)", rest):
        pre = 1
    return nums, pre


def _version_key(v: str) -> tuple:
    """旧接口：仅数字段（保留给其它调用方/兼容）。"""
    return _parse_version(v)[0]


def _needs_update(current: str, latest: str) -> bool:
    """远端正式版本是否比本机新。预发布/测试版永远不提示升级（beta 用户除外见下）。"""
    cur_nums, cur_pre = _parse_version(current)
    lat_nums, lat_pre = _parse_version(latest)
    if lat_pre:
        # 远端是 beta/预发布：不把它当正式更新推给普通用户
        return False
    n = max(len(cur_nums), len(lat_nums))
    a = cur_nums + (0,) * (n - len(cur_nums))
    b = lat_nums + (0,) * (n - len(lat_nums))
    if b > a:
        return True
    # 本机是 beta/rc，远端正式版同数字（1.1.0-beta → 1.1.0）：提示转正
    return b == a and cur_pre == 1


def _release_notes(body: str, limit: int = 12) -> list:
    """从 Release 正文里取更新要点：优先 markdown 列表项，否则取非空行（截断 200 字）。"""
    text = str(body or "").replace("\r\n", "\n").strip()
    if not text:
        return []
    items = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith(("- ", "* ", "• ")):
            s = s[2:].strip()
        if not s or s.startswith("#") or s.startswith("下载："):
            continue
        if s.endswith(("：", ":")):
            continue   # 小节标题（本次更新：/ 主要更新：…）不是要点
        items.append(s[:200])
    return items[:limit]


def _pick_release(releases):
    """从 Releases 列表里挑「最新的正式（非 draft、非 prerelease）版本」。"""
    if not isinstance(releases, list):
        return None, "发布列表格式不对"
    candidates = []
    for r in releases:
        if not isinstance(r, dict):
            continue
        if r.get("draft") or r.get("prerelease"):
            continue
        tag = str(r.get("tag_name") or "").strip()
        nums, pre = _parse_version(tag)
        if not nums or pre in (1,):
            continue
        if not tag:
            continue
        candidates.append((nums, tag, r))
    if not candidates:
        return None, "没有找到正式版 Release"
    candidates.sort(key=lambda x: x[0])
    nums, tag, r = candidates[-1]
    version = tag.lstrip("vV")
    notes = _release_notes(r.get("body") or "")
    link = str(r.get("html_url") or "").strip()
    if link and not link.lower().startswith(("http://", "https://")):
        link = ""
    return {"version": version, "tag": tag, "notes": notes,
            "url": link or f"https://github.com/{REPO_SLUG}/releases/latest",
            "published_at": r.get("published_at") or ""}, ""


def _fetch_update(cancel: threading.Event, timeout: int = UPDATE_TIMEOUT) -> dict:
    """读 GitHub Releases（仅正式版）取最新版本；cancel 置位时尽快返回。

    只认最新正式 Release，不再读 main 分支上的 version.json —— 分支上可能有 beta。
    """
    last = ""
    urls = [UPDATE_RELEASES_URL, f"https://api.github.com/repos/{REPO_SLUG}/releases/latest"]
    bust = f"_pb={int(time.time())}"
    for base in urls:
        if cancel.is_set():
            return {"cancelled": True}
        url = base + ("&" if "?" in base else "?") + bust
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Patchbay-UpdateCheck/2.0",
                "Accept": "application/vnd.github+json",
            })
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read(512 * 1024)
            data = json.loads(raw.decode("utf-8"))
            if isinstance(data, list):
                rel, why = _pick_release(data)
                if rel is None:
                    last = why
                    continue
            elif isinstance(data, dict) and not data.get("draft") and not data.get("prerelease"):
                rel, why = _pick_release([data])
                if rel is None:
                    last = why
                    continue
            else:
                last = "最新 Release 是预发布版，已跳过"
                continue
            rel["source"] = url
            return rel
        except Exception as e:
            last = f"{type(e).__name__}: {e}"
    return {"error": last or "无法获取远端版本"}


def _git(args, cwd, timeout: int = 60):
    """跑一条 git 命令；返回 (returncode, stdout, stderr)。"""
    exe = shutil.which("git") or "git"
    try:
        p = _proc.run(
            [exe] + list(args), cwd=cwd, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
        )
        return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()
    except subprocess.TimeoutExpired:
        return 124, "", "git 命令超时"
    except Exception as e:
        return 1, "", str(e)


def _update_block_reason() -> str:
    """能不能现在更新：非 git 安装、没装 git、还有对话在跑都不行。"""
    if not os.path.isdir(os.path.join(ROOT, ".git")):
        return "当前安装不是 git 仓库，请从 Releases 下载新版"
    if not shutil.which("git"):
        return "没有找到 git 命令，请先安装 Git"
    with LOCK:
        busy = bool(STATE.get("busy") or STATE.get("pending"))
    if busy:
        return "还有对话在生成，等这一轮结束后再更新"
    if FORK and _q_size():
        return "还有任务在排队，稍后再更新"
    return ""


def _apply_update(root: str = ROOT):
    """更新到**最新正式 Release 的 tag**（不是 main 分支的 tip）；返回 (ok, message, version, commits)。

    先查 GitHub Releases 拿最新正式版 tag，再 fetch 该 tag 并 --ff-only 合并；
    不碰未提交改动、不 reset、不碰带未提交修改的工作区；预发布 tag 不会被选中。
    """
    rc, branch, _ = _git(["rev-parse", "--abbrev-ref", "HEAD"], root)
    if rc != 0 or not branch or branch == "HEAD":
        return False, "读不到当前分支（可能不是 git 仓库）", "", 0
    cancel = threading.Event()
    rel = _fetch_update(cancel, timeout=UPDATE_TIMEOUT)
    if rel.get("error") or not rel.get("version"):
        return False, "无法确认最新正式版：" + str(rel.get("error") or "未知错误"), "", 0
    tag = str(rel.get("tag") or ("v" + rel["version"]))
    latest = str(rel["version"])
    if not _needs_update(_local_version(root), latest):
        return True, "已是最新正式版", _local_version(root), 0
    rc, _, err = _git(["fetch", "origin", f"refs/tags/{tag}"], root, timeout=150)
    if rc != 0:
        return False, "拉取更新失败：" + (err or "网络不可用"), "", 0
    rc, sha, err = _git(["rev-parse", f"{tag}^{{commit}}"], root)
    if rc != 0 or not sha:
        return False, "找不到正式版 tag：" + tag, "", 0
    rc, _, _ = _git(["merge-base", "--is-ancestor", "HEAD", sha], root)
    if rc != 0:
        return False, f"当前代码不是 {tag} 的直系旧版本，无法自动更新，请手动处理", "", 0
    rc, count, _ = _git(["rev-list", "--count", f"HEAD..{sha}"], root)
    try:
        commits = int(count or 0)
    except ValueError:
        commits = 0
    if commits <= 0:
        return True, "已是最新正式版", _local_version(root), 0
    rc, dirty, _ = _git(["status", "--porcelain", "--untracked-files=no"], root)
    if rc == 0 and dirty:
        first = dirty.splitlines()[0][:100]
        return False, f"本地有未提交的改动，请先提交或还原（{first}）", "", 0
    rc, out, err = _git(["merge", "--ff-only", sha], root, timeout=150)
    if rc != 0:
        return False, "合并失败：" + (err or out or "请手动处理后重试"), "", 0
    return True, f"更新完成（{tag}）", _local_version(root), commits


def _schedule_restart(delay: int = 2) -> bool:
    """拉完代码后自重启：等响应发回页面 → 杀掉自己 → 重新拉起 Patchbay 桌面壳。"""
    launcher = os.path.join(ROOT, "Patchbay.cmd")
    if not os.path.isfile(launcher):
        return False
    pid = os.getpid()
    cmd = (
        f'ping -n {max(2, int(delay) + 1)} 127.0.0.1 >nul & '
        f'taskkill /PID {pid} /F >nul 2>&1 & '
        f'start "" /b "{launcher}"'
    )
    flags = 0
    if hasattr(subprocess, "DETACHED_PROCESS"):
        flags |= subprocess.DETACHED_PROCESS
    if hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
        flags |= subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        try:
            gateway.stop()
        except Exception:
            pass
        subprocess.Popen(
            ["cmd", "/c", cmd], cwd=ROOT, creationflags=flags,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True,
        )
        return True
    except Exception:
        return False


_TURN_ID_RE = re.compile(r"^[0-9A-Za-z._-]+$")


def _read_turn_raw(root: str, rid: str, tid: str):
    """读 turns/<tid>.json 的原始落盘（重试取 prompt 原文只认这份，§5.7）。"""
    if not _TURN_ID_RE.fullmatch(str(tid or "")):
        return None, ""
    runs_root = os.path.realpath(os.path.join(root, "runs"))
    rdir = os.path.realpath(os.path.join(runs_root, rid))
    if os.path.dirname(rdir) != runs_root or not os.path.isdir(rdir):
        return None, ""
    store = RunStore(root, run_id=rid)
    path = store.turn_path(tid)
    try:
        if not os.path.isfile(path):
            return None, ""
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return None, ""
    return raw, path


def _turn_recoverable(raw) -> bool:
    """§5.6：capture 层（timeout / extract_failed）且 output 为空的失败轮才可补抓。"""
    if not isinstance(raw, dict):
        return False
    status = str(raw.get("status") or "")
    if status == "ok" or str(raw.get("output") or "").strip():
        return False
    reason = str((raw.get("extra") or {}).get("reason") or "")
    layer = str(raw.get("layer") or "").strip() or layer_of(status, reason)
    kind = str(raw.get("error_kind") or "").strip() or error_kind_of(status, reason)
    return layer == "capture" and kind in ("timeout", "extract_failed")


def _switch_workbuddy_desktop(run_id: str = "", sid: str = "", title: str = ""):
    """同步切换到 WorkBuddy 桌面端（在线程安全的 lane/worker 线程里执行）。"""
    payload = {"lane": "workbuddy", "run_id": str(run_id or ""),
               "sid": str(sid or ""), "title": str(title or ""),
               "ev": threading.Event(), "box": {}}
    ev, box = payload["ev"], payload["box"]
    if FORK:
        _q_push("workbuddy", ("switch_desktop", payload))
    else:
        CMD.put(("switch_desktop", payload))
    if not ev.wait(90):
        return 504, {"ok": False, "error": "切换 WorkBuddy 桌面端超时"}
    if not box.get("ok"):
        return int(box.get("code") or 500), {
            "ok": False, "error": box.get("error") or "切换 WorkBuddy 桌面端失败"}
    return 200, {"ok": True, **{k: v for k, v in box.items() if k != "ok"}}


def _retry_action(payload, root=None):
    """POST /api/retry 的后端逻辑（§5.7）。

    返回 (code, body)。`refresh`/`edit_prompt`/`recover` 在此处理；
    `resend`（openai）与 `not_wired` 依赖尚未实现的步 3/6，返回明确中文错误。
    """
    root = root or ROOT
    if not isinstance(payload, dict):
        payload = {}
    rid = str(payload.get("run_id") or "").strip()
    tid = str(payload.get("turn_id") or "").strip()
    button = str(payload.get("button") or "").strip()
    if not rid or not tid or not button:
        return 400, {"ok": False, "error": "参数不对"}
    if button not in decide.BUTTONS:
        return 400, {"ok": False, "error": "按钮不认识"}
    if (rid in (".", "..") or not _TURN_ID_RE.fullmatch(rid)):
        return 400, {"ok": False, "error": "参数不对"}
    runs_root = os.path.realpath(os.path.join(root, "runs"))
    rdir = os.path.realpath(os.path.join(runs_root, rid))
    if os.path.dirname(rdir) != runs_root or not os.path.isdir(rdir):
        return 404, {"ok": False, "error": "run 不存在"}
    raw, path = _read_turn_raw(root, rid, tid)
    if not raw:
        return 404, {"ok": False, "error": "回合不存在"}
    lane = str(raw.get("agent") or "").strip()
    if lane not in LANE_NAMES:
        return 400, {"ok": False, "error": "这条回合不是模型回合"}
    try:
        drv = lane_driver(lane, load_bind(rdir))
    except Exception:
        drv = driver_for(lane)
    target = decide.retry_target(button, drv)

    if button == "switch_desktop":
        if lane != "workbuddy" or str(drv) != "openai":
            return 409, {"ok": False, "error": "只有走内置模型的小陈槽位支持切到 WorkBuddy 桌面端"}
        with LOCK:
            rec = RUNS.get(rid) or {}
            busy = bool(rec.get("busy")
                        or (rec.get("lanes") or {}).get(lane, {}).get("busy"))
            if STATE.get("run_id") == rid and STATE.get("busy"):
                busy = True
        if busy:
            return 409, {"ok": False, "error": "这个会话还在跑，等这一轮结束再切"}
        code, body = _switch_workbuddy_desktop(rid)
        if code != 200:
            return code, body
        text = str(raw.get("prompt") or "")
        direct = bool((raw.get("extra") or {}).get("direct"))
        queued = bool(text.strip())
        if queued:
            store = RunStore(ROOT, run_id=rid)
            if FORK:
                CORE._enqueue_ask("workbuddy", text, store=store, direct=direct)
            else:
                CMD.put(("ask", {"lane": "workbuddy", "run_id": rid,
                                 "text": text, "direct": direct,
                                 "persist": True, "active": False}))
            with LOCK:
                tip = "已切到 WorkBuddy 桌面端，正在让小陈继续上一轮…"
                if STATE.get("run_id") == rid:
                    STATE["status"] = tip
                rec = RUNS.get(rid)
                if rec is not None:
                    rec["status"] = tip
            body = dict(body, queued=True, status=tip)
        else:
            body = dict(body, queued=False,
                        status=body.get("status") or "已切到 WorkBuddy 桌面端")
        return 200, {"ok": True, "action": "switch_desktop", **body}

    if target == "refresh":
        return 200, {"ok": True, "action": "refresh"}
    if target == "edit_prompt":
        return 200, {"ok": True, "action": "edit_prompt",
                     "prompt": str(raw.get("prompt") or ""), "lane": lane}
    if button == "switch_model":
        if str(drv) != "openai":
            return 409, {"ok": False, "error": "只有内置 driver 的槽位支持换模型"}
        model = str((payload or {}).get("model") or "").strip()
        if not model:
            conf = upstream.configured_models()
            if conf:
                ids = [m["id"] for m in conf]
            else:
                try:
                    ids = upstream.probe(timeout=1.0)
                except Exception:
                    ids = None
            if ids is None:
                return 502, {"ok": False, "error": "读取 upstream 模型列表失败",
                             "action": "switch_model"}
            cur = upstream.lane_model(lane)
            return 200, {"ok": True, "action": "switch_model",
                         "models": ids, "current": cur}
        if str(raw.get("status") or "") == "ok":
            return 409, {"ok": False, "error": "这一轮已经成功，不需要重发"}
        with LOCK:
            rec = RUNS.get(rid) or {}
            busy = bool(rec.get("busy")
                        or (rec.get("lanes") or {}).get(lane, {}).get("busy"))
            if STATE.get("run_id") == rid and STATE.get("busy"):
                busy = True
        if busy:
            return 409, {"ok": False, "error": "这个会话还在跑，等这一轮结束再重发"}
        item = {"run_id": rid, "tid": tid, "lane": lane, "model": model}
        if FORK:
            _q_push(lane, ("resend", item))
        else:
            CMD.put(("resend", item))
        with LOCK:
            if STATE.get("run_id") == rid:
                STATE["status"] = f"正在用 {model} 重发本轮…"
            rec = RUNS.get(rid)
            if rec is not None:
                rec["status"] = f"正在用 {model} 重发本轮…"
        return 200, {"ok": True, "action": "switch_model", "queued": True,
                     "model": model, "status": f"正在用 {model} 重发本轮…"}
    if button == "fold_now":
        if str(drv) != "openai":
            return 409, {"ok": False, "error": "只有内置 driver 的槽位支持折叠"}
        if str(raw.get("status") or "") == "ok":
            return 409, {"ok": False, "error": "这一轮已经成功，不需要折叠"}
        with LOCK:
            rec = RUNS.get(rid) or {}
            busy = bool(rec.get("busy")
                        or (rec.get("lanes") or {}).get(lane, {}).get("busy"))
            if STATE.get("run_id") == rid and STATE.get("busy"):
                busy = True
        if busy:
            return 409, {"ok": False, "error": "这个会话还在跑，等这一轮结束再折叠"}
        if FORK:
            _q_push(lane, ("fold", {"run_id": rid, "tid": tid, "lane": lane}))
        else:
            CMD.put(("fold", {"run_id": rid, "tid": tid, "lane": lane}))
        with LOCK:
            if STATE.get("run_id") == rid:
                STATE["status"] = "正在压缩前文…"
            rec = RUNS.get(rid)
            if rec is not None:
                rec["status"] = "正在压缩前文…"
        return 200, {"ok": True, "action": "fold_now", "queued": True,
                     "status": "正在压缩前文…"}
    if target == "not_wired":
        msg = {"switch_model": "换模型要等内置 driver 接入后（步 3/6）才可用",
               "fold_now": "压缩前文要等 fold 接入后（步 5.6）才可用",
               "open_settings": "打开设置入口尚未接入（步 6）"}.get(
                   button, "这个按钮暂未接入")
        return 400, {"ok": False, "error": msg, "action": "not_wired"}
    if target == "resend":
        if str(raw.get("status") or "") == "ok":
            return 409, {"ok": False, "error": "这一轮已经成功，不需要重发"}
        with LOCK:
            rec = RUNS.get(rid) or {}
            busy = bool(rec.get("busy")
                        or (rec.get("lanes") or {}).get(lane, {}).get("busy"))
            if STATE.get("run_id") == rid and STATE.get("busy"):
                busy = True
        if busy:
            return 409, {"ok": False, "error": "这个会话还在跑，等这一轮结束再重发"}
        if FORK:
            _q_push(lane, ("resend", {"run_id": rid, "tid": tid, "lane": lane}))
        else:
            CMD.put(("resend", {"run_id": rid, "tid": tid, "lane": lane}))
        with LOCK:
            if STATE.get("run_id") == rid:
                STATE["status"] = "正在重新发送…"
            rec = RUNS.get(rid)
            if rec is not None:
                rec["status"] = "正在重新发送…"
        return 200, {"ok": True, "action": "resend", "queued": True,
                     "status": "正在重新发送…"}
    if target != "recover":
        return 400, {"ok": False, "error": "不认识的动作", "action": target}

    # recover：只补抓，不重发（§5.6 / §5.7）
    if not _turn_recoverable(raw):
        return 409, {"ok": False, "error": "这条回合不是可补抓的 capture 失败"}
    if FORK:
        with LOCK:
            rec = RUNS.get(rid) or {}
            busy = bool(rec.get("busy")
                        or (rec.get("lanes") or {}).get(lane, {}).get("busy"))
        if busy:
            return 409, {"ok": False, "error": "这个会话还在跑，等这一轮结束再补抓"}
        _q_push(lane, ("recover", {"run_id": rid, "tid": tid}))
    else:
        CMD.put(("recover", {"run_id": rid, "tid": tid}))
    with LOCK:
        if STATE.get("run_id") == rid:
            STATE["status"] = "正在重新读取页面…（最多 8 秒）"
        rec = RUNS.get(rid)
        if rec is not None:
            rec["status"] = "正在重新读取页面…（最多 8 秒）"
    return 200, {"ok": True, "action": "recover", "queued": True,
                 "status": "正在重新读取页面…（最多 8 秒）"}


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
            drv = (q.get("driver") or [""])[0].strip()
            if target not in ("doubao", "workbuddy"):
                self._json({"error": "unknown target"}, 400)
                return
            if drv and drv not in DRIVERS:
                self._json({"error": "unknown driver"}, 400)
                return
            # Playwright 的同步对象只能在创建它的线程里用，所以借 worker 线程跑
            ev = threading.Event()
            box = {}
            CMD.put(("sessions", (target, ev, box, drv)))
            ev.wait(25)
            if not box:
                self._json({"ok": False, "error": "后台忙，等一轮跑完再刷新"})
                return
            if "error" in box:
                self._json({"ok": False, "error": box["error"]})
                return
            self._json({"ok": True, "items": box["items"], "current": box["current"],
                        "builtin": bool(box.get("builtin")),
                        "occupied": occupation_map(ROOT)})
            return
        if path == "/api/models":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            target = (q.get("target") or [""])[0]
            if target not in ("doubao", "workbuddy"):
                self._json({"error": "unknown target"}, 400)
                return
            try:
                drv_now = _lane_drivers_snapshot().get(target, "") or ""
            except Exception:
                drv_now = ""
            refresh = (q.get("refresh") or [""])[0].lower() in ("1", "true", "yes")
            if not refresh:
                # 缓存只对“同一个槽位 + 同一个 driver”有效：换了 run/driver 就作废重读
                got = _models_cache_get(target, drv_now)
                if got is not None:
                    self._json(got)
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
                        "items": box.get("items", []), "builtin": bool(box.get("builtin")),
                        "driver": box.get("driver") or drv_now,
                        "labels": box.get("labels") or {},
                        "configured": bool(box.get("configured")),
                        "cached": False})
            return
        if path == "/api/state":
            _sync_active()
            with LOCK:
                rid = STATE.get("run_id") or ""
                STATE["pending"] = (_pending_for(rid)
                                    if FORK and rid else CMD.qsize())
                data = dict(STATE)
                if FORK:
                    data["active_run"] = rid
            _sync_drivers(data, rid)
            if FORK:
                data["runs"] = _public_runs()
            if rid:
                try:
                    _has_oa, _folds = _run_fold_info(rid)
                    if _has_oa:
                        data["folds"] = _folds
                except Exception:
                    pass
                _turns_now = data.get("turns") or []
                if any(isinstance(t, dict) and isinstance(t.get("usage"), dict)
                       for t in _turns_now):
                    data["usage"] = _usage_summary(_turns_now)
            try:
                data["tools"] = tool_runtime.tools_status()
            except Exception as e:
                data["tools"] = {"enabled": False, "error": str(e)}
            try:
                data["pending_tool_approval"] = _pending_tool_approval()
            except Exception:
                data["pending_tool_approval"] = None
            data["role"] = role
            data["pid"] = os.getpid()
            data["boot_at"] = BOOT_AT
            try:
                data["gateway"] = gateway.status()
            except Exception as e:
                data["gateway"] = {"enabled": False, "running": False,
                                   "error": str(e)}
            try:
                data["right_idle"] = _right_idle_snapshot(data["gateway"])
            except Exception:
                data["right_idle"] = {"idle": False}
            try:
                data["channels"] = _lane_channels_snapshot(data["gateway"])
            except Exception:
                data["channels"] = {}
            try:
                data["lane_drivers"] = _lane_drivers_snapshot()
            except Exception:
                data["lane_drivers"] = {}
            try:
                # 顶部模型按钮的显示名：只给走内置 harness 的槽位用配置清单里的显示名
                ld = data.get("lane_drivers") or {}
                conf = upstream.configured_models()
                label_map = {m["id"]: (m.get("name") or "") for m in conf}
                data["model_labels"] = {}
                dm = dict(data.get("models") or {})
                for ln in LANE_NAMES:
                    if ld.get(ln) == "openai":
                        cur = upstream.lane_model(ln)
                        data["model_labels"][ln] = label_map.get(cur, "")
                        dm[ln] = cur
                    else:
                        data["model_labels"][ln] = ""
                        md = (data.get("model_drivers") or {}).get(ln, "")
                        if md != ld.get(ln):
                            dm[ln] = ""    # 旧值是别的 driver 的模型：不能当成这个槽的当前模型
                data["models"] = dm
            except Exception:
                data["model_labels"] = {}
            self._json(data)
            return
        if path == "/api/gateway":
            self._json({"ok": True, **gateway.status()})
            return
        if path == "/api/tools":
            self._json({"ok": True, **tool_runtime.tools_status()})
            return
        if path == "/api/builtin/config":
            self._json({"ok": True, **_builtin_config_payload()})
            return
        if path == "/api/builtin/models":
            # 配置弹窗的「获取可用模型」：只读上游 /models，供勾选加入清单
            items = upstream.available_models(timeout=8.0)
            if items is None:
                if not upstream.configured():
                    self._json({"ok": False, "error": "还没有配置上游地址"}, 400)
                else:
                    self._json({"ok": False, "error": "读取上游模型列表失败，请检查上游地址、密钥是否可达"}, 502)
                return
            self._json({"ok": True, "items": items})
            return
        if path == "/api/runs":
            self._json({"ok": True, "items": RunStore.list_runs(ROOT)})
            return
        if path == "/api/runs/stats":
            self._json(_runs_stats(ROOT))
            return
        if path == "/api/runs/gc/candidates":
            self._json(_runs_candidates(ROOT))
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
            # RunStore 构造会建目录：先确认 run 真存在，避免读错 id 也留下空记录
            if (not re.fullmatch(r"[A-Za-z0-9._-]+", rid)
                    or not os.path.isdir(os.path.join(ROOT, "runs", rid))):
                self._json({"ok": False, "error": "not found"}, 404)
                return
            bind = load_bind(os.path.join(ROOT, "runs", rid))
            meta = RunMeta.load(os.path.join(ROOT, "runs", rid), rid)
            view = RunStore.load_merged_view(ROOT, rid)
            with LOCK:
                rec = RUNS.get(rid) or {}
                fail_hint = rec.get("fail_hint")
            _has_oa, _folds = _run_fold_info(rid)
            self._json({"ok": True, "run_id": rid, "bind": bind_sessions(bind),
                        "kind": meta.kind, "state": meta.state,
                        "origin_lane": meta.origin_lane,
                        "parent_id": meta.parent_id, "fork_seq": meta.fork_seq,
                        "topic": bind.get("topic") or "",
                        "turns": view["turns"], "merged": view["merged"],
                        "fail_hint": fail_hint,
                        "usage": _usage_summary(view["turns"]),
                        "folds": _folds})
            return
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        global UPDATE_CANCEL, UPDATE_TOKEN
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

        if path == "/api/update/check":
            token = str(payload.get("token") or "")[:80]
            with UPDATE_LOCK:
                if UPDATE_CANCEL is not None:
                    UPDATE_CANCEL.set()
                UPDATE_CANCEL = threading.Event()
                UPDATE_TOKEN = token
                cancel = UPDATE_CANCEL
            ev, box = threading.Event(), {}

            def run():
                try:
                    box.update(_fetch_update(cancel))
                except Exception as e:
                    box["error"] = str(e)
                finally:
                    ev.set()

            threading.Thread(target=run, daemon=True).start()
            if not ev.wait(UPDATE_WAIT):
                self._json({"ok": False, "error": "检查超时", "cancelled": cancel.is_set()})
                return
            if cancel.is_set() or box.get("cancelled"):
                self._json({"ok": False, "cancelled": True})
                return
            if box.get("error"):
                self._json({"ok": False, "error": box["error"]})
                return
            current = _local_version()
            latest = str(box.get("version") or "")
            self._json({"ok": True, "current": current, "latest": latest,
                        "update": _needs_update(current, latest),
                        "notes": box.get("notes") or [], "url": box.get("url") or "",
                        "tag": box.get("tag") or "", "published_at": box.get("published_at") or "",
                        "source": "release"})
            return

        if path == "/api/update/apply":
            if role != "boss":
                self._json({"ok": False, "error": "该操作仅老板可用"}, 403)
                return
            if not payload.get("confirm"):
                self._json({"ok": False, "error": "缺少确认标记"}, 400)
                return
            with UPDATE_APPLY_LOCK:
                if UPDATE_APPLY["running"]:
                    self._json({"ok": False, "error": "正在更新，请稍候"}, 409)
                    return
                reason = _update_block_reason()
                if reason:
                    self._json({"ok": False, "error": reason}, 409)
                    return
                UPDATE_APPLY["running"] = True
            try:
                ok, msg, version, commits = _apply_update()
            finally:
                with UPDATE_APPLY_LOCK:
                    UPDATE_APPLY["running"] = False
            if not ok:
                self._json({"ok": False, "error": msg}, 409)
                return
            restart = _schedule_restart() if commits > 0 else False
            with LOCK:
                STATE["status"] = msg
            self._json({"ok": True, "updated": commits > 0, "commits": commits,
                        "version": version, "message": msg, "restart": restart})
            return

        if path == "/api/update/cancel":
            token = str(payload.get("token") or "")[:80]
            with UPDATE_LOCK:
                if UPDATE_CANCEL is not None and (not token or token == UPDATE_TOKEN):
                    UPDATE_CANCEL.set()
            self._json({"ok": True})
            return

        if path == "/api/model":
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
        elif path == "/api/session/new":
            if not FORK:
                self._json({"ok": False, "error": "PB_FORK 未开启"}, 400)
                return
            bind = payload.get("bind") or {}
            ev, box = threading.Event(), {}
            item = {"bind": bind, "ev": ev, "box": box}
            if _authoritative_block("session_new", item):
                self._json({"ok": False, "error": "runs_active"}, 409)
                return
            if not ev.wait(60):
                self._json({"ok": False, "error": "创建超时"}, 503)
                return
            if box.get("error"):
                self._json({"ok": False, "error": box["error"],
                            "run_id": box.get("run_id") or ""},
                           int(box.get("code") or 409))
                return
            self._json({"ok": True, "run_id": box.get("run_id") or ""})
            return
        elif path == "/api/rename":
            rid = (payload.get("run_id") or "").strip()
            title = (payload.get("title") or "").strip()
            if not rid or not title:
                self._json({"ok": False, "error": "参数不对"}, 400)
                return
            rdir = os.path.join(ROOT, "runs", rid)
            if not os.path.isdir(rdir):
                self._json({"ok": False, "error": "run 不存在"}, 404)
                return
            meta = RunMeta.load(rdir, rid)
            meta.topic = title[:120]
            meta.updated_at = time.strftime("%Y-%m-%dT%H:%M:%S")
            try:
                meta.save(rdir)
            except Exception as e:
                self._json({"ok": False, "error": str(e)}, 500)
                return
            # Patchbay 名为主，harness 名为辅：WB rename 失败只记日志，不回滚
            # 不写死右槽：哪一槽（driver 为 cdp:workbuddy）绑定了客户端会话就同步哪一槽
            harness = ""
            wb_lane = ""
            sid = ""
            for x in load_bind(rdir)["lanes"]:
                if x.get("driver") == "cdp:workbuddy" and str(x.get("session_id") or ""):
                    wb_lane = x.get("lane") or ""
                    sid = str(x.get("session_id") or "")
                    break
            if FORK and sid and wb_lane:
                ev, box = threading.Event(), {}
                CMD.put(("rename", {"lane": wb_lane, "sid": sid,
                                    "title": meta.topic, "ev": ev, "box": box}))
                if ev.wait(15):
                    harness = "ok" if box.get("ok") else "failed"
                else:
                    harness = "timeout"
                if harness != "ok":
                    print(f"[rename] {rid} WB 同步{harness}：{box.get('error') or ''}",
                          flush=True)
            self._json({"ok": True, "title": meta.topic, "harness": harness})
            return
        elif path == "/api/workbuddy/desktop":
            rid = str(payload.get("run_id") or "").strip()
            if not rid:
                with LOCK:
                    rid = str(STATE.get("run_id") or "")
            if rid:
                if (rid in (".", "..") or not _TURN_ID_RE.fullmatch(rid)
                        or not os.path.isdir(os.path.join(ROOT, "runs", rid))):
                    rid = ""
            if rid:
                with LOCK:
                    rec = RUNS.get(rid) or {}
                    busy = bool(rec.get("busy")
                                or (rec.get("lanes") or {}).get("workbuddy", {}).get("busy"))
                    if STATE.get("run_id") == rid and STATE.get("busy"):
                        busy = True
                if busy:
                    self._json({"ok": False, "error": "这个会话还在跑，等这一轮结束再切"}, 409)
                    return
            code, body = _switch_workbuddy_desktop(rid)
            self._json(body, code if code != 200 else 200)
            return
        elif path == "/api/gateway/toggle":
            if role != "boss":
                self._json({"ok": False, "error": "该操作仅老板可用"}, 403)
                return
            want = payload.get("enabled")
            if want is None:
                want = not gateway.enabled()
            want = bool(want)
            try:
                gateway.set_enabled(want)
                switched = None
                if want:
                    st = gateway.start()
                    if not st.get("running"):
                        gateway.set_enabled(False)
                        gateway.stop()
                        self._json({"ok": False, "error": st.get("error") or "内置网关启动失败",
                                    "gateway": st}, 502)
                        return
                    switched = _switch_workbuddy_to_gateway()
                else:
                    gateway.stop()
                # 写回本地配置：下次启动沿用（默认仍是关）
                try:
                    gateway.set_enabled_persisted(want)
                except Exception:
                    pass
                # 开关变化后重新探测上游模型列表（只读）
                threading.Thread(target=_probe_upstream_once, daemon=True).start()
                self._json({"ok": True, "gateway": gateway.status(),
                            "switched": switched})
            except Exception as e:
                self._json({"ok": False, "error": str(e)}, 500)
            return
        elif path == "/api/builtin/config":
            if role != "boss":
                self._json({"ok": False, "error": "该操作仅老板可用"}, 403)
                return
            try:
                code, body = _builtin_config_save(payload)
                self._json(body, code)
            except Exception as e:
                self._json({"ok": False, "error": str(e)}, 500)
            return
        elif path == "/api/tools/config":
            if role != "boss":
                self._json({"ok": False, "error": "该操作仅老板可用"}, 403)
                return
            try:
                code, body = _tools_config_save(payload)
                self._json(body, code)
            except Exception as e:
                self._json({"ok": False, "error": str(e)}, 500)
            return
        elif path == "/api/retry":
            code, body = _retry_action(payload)
            self._json(body, code)
            return
        elif path in ("/api/unfold", "/api/fold/unfold"):
            code, body = _unfold_action(payload)
            self._json(body, code)
            return
        elif path == "/api/run/activate":
            if not FORK:
                self._json({"ok": False, "error": "PB_FORK 未开启"}, 400)
                return
            rid = (payload.get("run_id") or "").strip()
            if (not rid or rid in (".", "..")
                    or not re.fullmatch(r"[A-Za-z0-9._-]+", rid)):
                self._json({"ok": False, "error": "参数不对"}, 400)
                return
            runs_root = os.path.realpath(os.path.join(ROOT, "runs"))
            rdir = os.path.realpath(os.path.join(runs_root, rid))
            if os.path.dirname(rdir) != runs_root or not os.path.isdir(rdir):
                self._json({"ok": False, "error": "run 不存在"}, 404)
                return
            meta = RunMeta.load(rdir, rid)
            if meta.kind != "discuss":
                self._json({"ok": False, "error": "分支子记录不能设为当前会话"}, 409)
                return
            if meta.state not in ("running", "frozen", "disputed"):
                self._json({"ok": False, "error": f"run 当前 {meta.state}，不能恢复"}, 409)
                return
            bind = load_bind(rdir)
            # 内置 driver 的槽本来就没有客户端会话 id，不能因此判成「只能回放」
            if not any(str(x.get("session_id") or "").strip()
                       or x.get("driver") == "openai" for x in bind["lanes"]):
                self._json({"ok": False, "error": "没有绑定会话，只能回放"}, 409)
                return
            allow = bool(payload.get("allow_switch"))
            with LOCK:
                active = STATE.get("run_id") or ""
            if active == rid:
                self._json({"ok": True, "activated": True, "already": True,
                            "state": meta.state})
                return
            if active and not allow:
                self._json({"ok": True, "activated": False, "reason": "runs_active",
                            "state": meta.state})
                return
            if not _restore_active_run(rid, allow_switch=allow):
                self._json({"ok": True, "activated": False, "reason": "runs_active",
                            "state": meta.state})
                return
            self._json({"ok": True, "activated": True, "state": meta.state})
            return
        elif path == "/api/runs/gc":
            code, body = _runs_gc(payload, role=role)
            self._json(body, code)
            return
        elif path == "/api/delete":
            rid = (payload.get("run_id") or "").strip()
            if (not rid or rid in (".", "..")
                    or not re.fullmatch(r"[A-Za-z0-9._-]+", rid)):
                self._json({"ok": False, "error": "参数不对"}, 400)
                return
            with DELETE_LOCK:
                runs_root = os.path.realpath(os.path.join(ROOT, "runs"))
                rdir = os.path.realpath(os.path.join(runs_root, rid))
                # 目录必须直属于 runs/，挡掉 "."/".." 与 Windows 尾部点号归一化
                if os.path.dirname(rdir) != runs_root or not os.path.isdir(rdir):
                    self._json({"ok": False, "error": "run 不存在"}, 404)
                    return
                reason = _delete_block_reason(rid)
                if reason:
                    self._json({"ok": False, "error": reason}, 409)
                    return
                try:
                    deleted = _delete_run_tree(rid)
                except Exception as e:
                    self._json({"ok": False, "error": str(e)}, 500)
                    return
            self._json({"ok": True, "run_id": rid, "deleted": deleted})
            return
        elif path == "/api/start":
            topic = (payload.get("topic") or "").strip()
            if not topic:
                self._json({"error": "空话题"}, 400)
                return
            item = {"topic": topic, "bind": payload.get("bind"), "role": role}
            if not FORK:
                # v1 语义不变：清掉队列里的一切，解除停止状态
                # （只读查询不是指令，不能在开新话题时被吞掉）
                _drain_nonpassive_cmd()
                _reset_pending()
                CANCEL.clear()
                CMD.put(("start", item))
            elif _authoritative_block("start", item):
                self._json({"ok": False, "error": "runs_active"}, 409)
                return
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
            if FORK:
                # W4.5：lane 占用期间（任一 run 在跑 / 补抓在途 / 已排队）拒绝切会话
                if _harness_busy(target):
                    self._json({"ok": False, "error": "harness_busy"}, 409)
                    return
                # 走 lane 线程同步执行，确保“返回成功”时已经切好
                ev, box = threading.Event(), {}
                CMD.put(("open", {"target": target, "id": sid, "ev": ev, "box": box}))
                ev.wait(25)
                if not box:
                    self._json({"ok": False, "error": "后台忙，等一轮跑完再试"}, 409)
                    return
                if "error" in box:
                    self._json({"ok": False, "error": box["error"]}, 409)
                    return
                self._json({"ok": True})
                return
            CMD.put(("open", {"target": target, "id": sid}))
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
                req_rid = (payload.get("run_id") or "").strip()
            rid = req_rid or active
            lane_hint = _mention_lane(payload.get("interject"))
            key = rid or "__new__"
            if lane_hint:
                key += "|" + lane_hint      # 双列/私聊按 lane 各算一条，互不误伤
            data = {
                "interject": payload.get("interject", ""),
                "bind": payload.get("bind") or {},
                "role": role,
                "run_id": rid,
                "pending_key": key,
                "pending_lane": lane_hint,
                "broadcast_id": payload.get("broadcast_id") or "",
            }
            if FORK:
                # 只接受当前主线 / 已存在的 direct run；其余明确 409，绝不“收了再丢”
                if rid and rid != active:
                    rdir = os.path.join(ROOT, "runs", rid)
                    if not os.path.isdir(rdir):
                        self._json({"ok": False, "error": "unknown run_id"}, 409)
                        return
                    m = RunMeta.load(rdir, rid)
                    if m.kind != "direct" or m.state != "running":
                        self._json({"ok": False,
                                    "error": f"run 不可接收指令（{m.kind}/{m.state}）"}, 409)
                        return
                elif rid:
                    m = RunMeta.load(os.path.join(ROOT, "runs", rid), rid)
                    if m.state != "running":
                        self._json({"ok": False,
                                    "error": f"run 当前 {m.state}，拒绝新指令"}, 409)
                        return
                with LOCK:
                    if PENDING.get(data["pending_key"], 0) > 0:
                        self._json({"ok": False, "error": "该 run 已有一条指令在排队"}, 409)
                        return
                    # 只有目标 lane 真的在忙（或前面已有定向指令）才需要等；
                    # 空闲时这条会立即发出，统一回 queued=True 会让界面误报“已排队”。
                    lane = ""
                    if rid and rid != active:
                        lane = (m.origin_lane
                                if m.origin_lane in LANE_NAMES else "doubao")
                    elif lane_hint:
                        lane = lane_hint
                    if not lane:
                        # 主线：首条固定发给 workbuddy，之后交给当前说话人
                        lane = ("workbuddy" if (not active or not STATE["turns"])
                                else (STATE["speaker"] or "workbuddy"))
                    waiting = (LANE_OCCUPY.get(lane, 0) > 0
                               or _lane_queue_has_ask_locked(lane))
                    _pending_inc_locked(data)
                    QUEUES["control"].append(("next", data))
                    QCOND.notify_all()
                self._json({"ok": True, "queued": waiting}, 202)
                return
            if not CMD.empty():
                self._json({"ok": False, "error": "已有一条指令在排队"}, 409)
                return
            data.pop("run_id", None)
            data.pop("pending_key", None)
            data.pop("pending_lane", None)
            CMD.put(("next", data))
            if busy:
                self._json({"ok": True, "queued": True})
                return
        elif path == "/api/tool/approve":
            if role != "boss":
                self._json({"ok": False, "error": "该操作仅本机管理员可用"}, 403)
                return
            code, body = _tool_approval_decision(
                payload.get("id") or payload.get("tool_call_id") or "",
                payload.get("decision") or "")
            self._json(body, code)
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
            if not FORK:
                # v1 语义不变：丢掉排队，下一条消息重新开 run
                # （只读查询不是指令，保留，免得界面在等一个永远不回的响应）
                _drain_nonpassive_cmd()
                _reset_pending()
                CANCEL.clear()
                CMD.put(("new", {}))
            elif _authoritative_block("new", {}):
                self._json({"ok": False, "error": "runs_active"}, 409)
                return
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
                if busy:
                    ev["cancel"].set()
                    ev["stop"].set()
                    if is_active:
                        CANCEL.set()
                        STOP.set()
                else:
                    # 没有在跑的回合：只清队列，不置停止标记，
                    # 否则下一次发送会被「已停止」永久拒绝。
                    ev["cancel"].clear()
                    ev["stop"].clear()
                    if is_active:
                        CANCEL.clear()
                        STOP.clear()
                if is_active:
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
RECOVER_MAX = 90         # 单条最多试 90 次
RECOVER_TTL = 90 * 60    # 90 分钟内都还有机会补回来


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
    """定时扫描当前 run：任一侧回合超时且没文本时，自动从页面补抓。

    ask() 到期才落盘，所以这里补的是“回答其实已经生成、
    只是当时没匹配上”的那一类。补抓走 Worker 队列，不并发操作页面。
    """
    while True:
        time.sleep(15)
        try:
            with LOCK:
                rid = STATE.get("run_id") or ""
                busy = bool(STATE.get("busy"))
                turns = list(STATE.get("turns") or [])
            queued = CMD.qsize() + (_q_size() if FORK else 0)
            if not rid or busy or queued or STOP.is_set():
                continue
            now = time.time()
            for t in reversed(turns):     # 最新的超时回合最可能还在页面上
                if t.get("agent") not in LANE_NAMES:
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
                    STATE["status"] = f"上一条超时，正在自动补抓 {t.get('id')}…"
                CMD.put(("recover", {"run_id": rid, "tid": t.get("id"),
                                     "lane": t.get("agent") or ""}))
                break
        except Exception:
            pass


def _save_builtin_lane_model(lane: str, name: str) -> bool:
    """把某个槽位的模型选择写回 patchbay.local.json 的 builtin.lane_models[lane]。

    两槽各存各的（doubao / workbuddy）；builtin.model 仍是没单独配过的槽位的默认值。
    """
    try:
        config.LOCAL_CONFIG.parent.mkdir(parents=True, exist_ok=True)
        try:
            data = json.loads(config.LOCAL_CONFIG.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        b = data.get("builtin")
        b = dict(b) if isinstance(b, dict) else {}
        lm = b.get("lane_models")
        lm = dict(lm) if isinstance(lm, dict) else {}
        lm[str(lane)] = str(name or "").strip()
        b["lane_models"] = lm
        data["builtin"] = b
        config.LOCAL_CONFIG.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        config._LOCAL = data
        cur = dict(getattr(config, "BUILTIN_LANE_MODELS", {}) or {})
        cur[str(lane)] = str(name or "").strip()
        config.BUILTIN_LANE_MODELS = cur
        return True
    except Exception:
        return False


def _builtin_config_payload() -> dict:
    """内置模型（OpenAI 兼容上游）配置快照：只给变量名与是否已设置，不回传密钥。"""
    s = upstream.settings()
    env_name = s.get("api_key_env") or "PATCHBAY_LLM_KEY"
    up = STATE.get("upstream") or {}
    models = up.get("models") if up.get("ok") else None
    return {
        "builtin": {
            "base_url": s.get("base_url", ""),
            "api_key_env": env_name,
            "model": s.get("model", ""),
            "timeout": s.get("timeout", 0),
            "models": upstream.configured_models(),
            "lane_models": dict(getattr(config, "BUILTIN_LANE_MODELS", {}) or {}),
            "configured": bool(upstream.configured()),
            "key_set": bool(os.environ.get(env_name)),
            "gateway_on": bool(gateway.enabled()),
        },
        "upstream": {"ok": models is not None, "models": models or []},
    }


def _builtin_config_save(payload: dict):
    """保存内置模型配置到 patchbay.local.json 的 builtin 子对象，并立即只读探测一次。"""
    payload = payload if isinstance(payload, dict) else {}
    base_url = str(payload.get("base_url") or "").strip().rstrip("/")
    api_key_env = str(payload.get("api_key_env") or "").strip() or "PATCHBAY_LLM_KEY"
    try:
        timeout = int(payload.get("timeout") or 900)
    except (TypeError, ValueError):
        return 400, {"ok": False, "error": "超时需为整数秒"}
    if timeout <= 0:
        timeout = 900
    if base_url and not re.match(r"^https?://", base_url):
        return 400, {"ok": False, "error": "上游地址需以 http:// 或 https:// 开头"}
    if any(ch.isspace() for ch in base_url):
        return 400, {"ok": False, "error": "上游地址不能包含空白"}
    old_model = str(getattr(config, "BUILTIN_MODEL", "") or "").strip()
    models = []
    if "models" in payload:
        # 新界面：提交模型清单 [{id, name}]，不提交活动模型（活动模型只由主界面顶部选）
        raw_models = payload.get("models")
        if raw_models is None:
            raw_models = []
        if not isinstance(raw_models, list):
            return 400, {"ok": False, "error": "模型清单需为数组"}
        if len(raw_models) > 200:
            return 400, {"ok": False, "error": "模型清单最多 200 个"}
        seen = set()
        for it in raw_models:
            if isinstance(it, str):
                it = {"id": it}
            if not isinstance(it, dict):
                return 400, {"ok": False, "error": "模型清单项格式不对"}
            mid = str(it.get("id") or "").strip()
            if not mid:
                continue
            if len(mid) > 200:
                return 400, {"ok": False, "error": "模型 ID 过长（最多 200 字符）"}
            if mid in seen:
                continue
            seen.add(mid)
            name = str(it.get("name") or "").strip()
            models.append({"id": mid, "name": name[:80]})
        if "model" in payload:
            model = str(payload.get("model") or "").strip()
            if model and model not in seen:
                return 400, {"ok": False, "error": "当前模型不在模型清单里：" + model}
        else:
            # 活动模型保持不变；若它被从清单里删掉了，回落到清单第一个
            model = old_model
            if model not in seen:
                model = models[0]["id"] if models else ""
    else:
        # 旧调用（不带 models）：只改活动模型，不动已配置的模型清单；
        # 清单为空时顶部仍回退到上游探测的完整列表（升级前的行为）。
        model = str(payload.get("model") or old_model).strip()
        models = upstream.configured_models()
        if models and model and model not in {m["id"] for m in models}:
            models.insert(0, {"id": model, "name": ""})
    # 两槽各自的活动模型（lane_models）：没单独配的槽位回落 builtin.model
    lane_models = {}
    raw_lm = getattr(config, "BUILTIN_LANE_MODELS", None)
    if isinstance(raw_lm, dict):
        for ln in ("doubao", "workbuddy"):
            v = str(raw_lm.get(ln) or "").strip()
            if v:
                lane_models[ln] = v
    if isinstance(payload.get("lane_models"), dict):
        lane_models = {}
        for ln in ("doubao", "workbuddy"):
            v = str(payload["lane_models"].get(ln) or "").strip()
            if v:
                lane_models[ln] = v
    if models:
        ids = {m["id"] for m in models}
        # 槽位选的模型被移出清单：清掉该槽位的覆盖，让它回落到仍在清单里的默认模型
        for ln in list(lane_models):
            if lane_models[ln] not in ids:
                lane_models.pop(ln, None)
    try:
        config.LOCAL_CONFIG.parent.mkdir(parents=True, exist_ok=True)
        try:
            data = json.loads(config.LOCAL_CONFIG.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        data["builtin"] = {
            "base_url": base_url,
            "api_key_env": api_key_env,
            "model": model,
            "timeout": timeout,
            "models": models,
            "lane_models": lane_models,
        }
        config.LOCAL_CONFIG.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        config._LOCAL = data
    except Exception as e:
        return 500, {"ok": False, "error": f"写入本地配置失败：{e}"}
    config.BUILTIN_BASE_URL = base_url
    config.BUILTIN_KEY_ENV = api_key_env
    config.BUILTIN_MODEL = model
    config.BUILTIN_MODELS = models
    config.BUILTIN_LANE_MODELS = lane_models
    config.BUILTIN_TIMEOUT = timeout
    try:
        with LOCK:
            MODEL_CACHE.clear()     # 主界面顶部下拉下次打开就按新清单列
    except Exception:
        pass
    threading.Thread(target=_probe_upstream_once, daemon=True).start()
    return 200, {"ok": True, **_builtin_config_payload()}


_TOOLS_SEARCH_PROVIDERS = ("", "tavily", "brave", "serpapi", "searxng")


def _tools_config_save(payload: dict):
    """保存网页搜索配置到 patchbay.local.json 的 tools 子对象（只存变量名，不存密钥）。"""
    payload = payload if isinstance(payload, dict) else {}
    provider = str(payload.get("search_provider") or "").strip().lower()
    if provider not in _TOOLS_SEARCH_PROVIDERS:
        return 400, {"ok": False,
                     "error": "不支持的搜索服务：可选 tavily / brave / serpapi / searxng，留空表示关闭"}
    key_env = str(payload.get("search_key_env") or "").strip() or "PATCHBAY_SEARCH_KEY"
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_env):
        return 400, {"ok": False, "error": "密钥环境变量名只能用字母、数字、下划线，且不能以数字开头"}
    endpoint = str(payload.get("search_endpoint") or "").strip().rstrip("/")
    if endpoint and (not re.match(r"^https?://", endpoint) or any(ch.isspace() for ch in endpoint)):
        return 400, {"ok": False,
                     "error": "搜索服务地址需以 http:// 或 https:// 开头，且不能包含空白"}
    if provider == "searxng" and not endpoint:
        return 400, {"ok": False,
                     "error": "searxng 需要填写搜索服务地址（本机 SearXNG 地址，如 http://127.0.0.1:8888/search）"}
    try:
        timeout = int(payload.get("search_timeout") or 15)
    except (TypeError, ValueError):
        return 400, {"ok": False, "error": "超时需为整数秒"}
    if timeout <= 0:
        timeout = 15
    timeout = min(timeout, 300)
    try:
        config.LOCAL_CONFIG.parent.mkdir(parents=True, exist_ok=True)
        try:
            data = json.loads(config.LOCAL_CONFIG.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        tools = data.get("tools")
        tools = dict(tools) if isinstance(tools, dict) else {}
        tools["search_provider"] = provider
        tools["search_key_env"] = key_env
        tools["search_endpoint"] = endpoint
        tools["search_timeout"] = timeout
        data["tools"] = tools
        config.LOCAL_CONFIG.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        config._LOCAL = data
    except Exception as e:
        return 500, {"ok": False, "error": f"写入本地配置失败：{e}"}
    config.TOOLS_SEARCH_PROVIDER = provider
    config.TOOLS_SEARCH_KEY_ENV = key_env
    config.TOOLS_SEARCH_ENDPOINT = endpoint
    config.TOOLS_SEARCH_TIMEOUT = timeout
    return 200, {"ok": True, **tool_runtime.tools_status()}


def _probe_upstream_once():
    """只读探一次上游模型列表并写入 STATE["upstream"]（失败静默）。"""
    try:
        ids = upstream.probe(timeout=1.0)
    except Exception:
        ids = None
    if ids is not None:
        with LOCK:
            STATE["upstream"] = {"ok": True, "models": ids}


def start_server(port=None):
    """起服务并把 serve_forever 丢到后台线程，返回 srv。桌面壳用这个。"""
    global WORKER, CORE
    os.makedirs(config.RUNTIME_DIR, exist_ok=True)
    try:
        from patchbay import _edge
        STATE["doubao_mode"] = _edge.mode()
    except Exception:
        STATE["doubao_mode"] = "visible"
    if FORK:
        # 执行端拓扑：control 一条 + 每条 lane 一条常驻线程；没有全局 Worker 消费所有队列
        CORE = Worker()
        WORKER = CORE
        threading.Thread(target=_dispatch_loop, daemon=True, name="pb-dispatch").start()
        threading.Thread(target=_control_loop, daemon=True, name="pb-control").start()
        for lane in LANE_NAMES:
            threading.Thread(target=_lane_loop, args=(lane,),
                             daemon=True, name=f"pb-lane-{lane}").start()
    else:
        WORKER = Worker()
        WORKER.start()
    ensure_leader_token()
    # 内置反代网关：仅当显式启用时随 Patchbay 拉起（默认关，关时什么都不做）
    if gateway.enabled():
        try:
            st = gateway.start()
            if not st.get("running"):
                print("内置网关未就绪：" + (st.get("error") or "未知原因"), flush=True)
        except Exception as e:
            print(f"内置网关启动失败：{e}", flush=True)
    # §6.4 启动探测：只读 GET /models，放后台线程，失败静默、不阻塞启动
    if upstream.configured():
        threading.Thread(target=_probe_upstream_once, daemon=True,
                         name="pb-upstream-probe").start()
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
    finally:
        try:
            gateway.stop()
        except Exception:
            pass


if __name__ == "__main__":
    main()
