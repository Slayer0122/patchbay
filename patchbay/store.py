"""RunStore：回合落盘 + 人读流水。"""

import json
import os
import re
import threading
import time

_RUN_ID_LOCK = threading.Lock()
_RUN_ID_STAMP = ""
_RUN_ID_SEQ = 0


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


def _clean_title(raw: str, limit: int = 20) -> str:
    """把话题/首句压成一句短标题：去客套、去句末标点、超长截断。"""
    s = re.sub(r"\s+", " ", (raw or "").strip())
    s = re.sub(r"^(话题|标题)\s*[:：]\s*", "", s)
    s = re.sub(r"^(请|麻烦|帮我|帮忙|请问|能不能|可以|我想|我需要|给我)\s*", "", s)
    s = re.split(r"[。！？!?\n]", s)[0].strip(" ，,；;：:、…")
    return (s[:limit] + "…") if len(s) > limit else s


class RunStore:
    def __init__(self, root: str, run_id: str | None = None):
        self.fork = fork_enabled()
        self.run_id = run_id or (
            _new_run_id(root) if self.fork else time.strftime("%Y%m%d-%H%M%S")
        )
        self.dir = os.path.join(root, "runs", self.run_id)
        os.makedirs(os.path.join(self.dir, "turns"), exist_ok=True)
        os.makedirs(os.path.join(self.dir, "raw"), exist_ok=True)
        if self.fork:
            os.makedirs(os.path.join(self.dir, "snapshots"), exist_ok=True)
            os.makedirs(os.path.join(self.dir, "merges"), exist_ok=True)
        self.n = 0

    def save(self, turn) -> str:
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
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

        q = turn.prompt.strip()
        if len(q) > 2000:
            q = q[:2000] + "\n\n（已截断）"
        with open(os.path.join(self.dir, "transcript.md"), "a", encoding="utf-8") as f:
            f.write(f"\n## [{tid}] {turn.agent} · {turn.status} · {turn.duration_ms} ms\n\n")
            f.write(f"**问：**\n\n{q}\n\n")
            f.write(f"**答：**\n\n{turn.output.strip()}\n\n")

        return path

    def bind(self, info: dict):
        """记下这段 run 绑的是两边哪个会话（重启后靠它把历史和 harness 对上）。"""
        with open(os.path.join(self.dir, "bind.json"), "w", encoding="utf-8") as f:
            json.dump(info, f, ensure_ascii=False, indent=2)

    def patch_turn(self, tid: str, *, output: str, status: str, extra: dict):
        """就地改一条已经落盘的回合（补抓文本用），不改回合编号。"""
        path = os.path.join(self.dir, "turns", f"{tid}.json")
        with open(path, encoding="utf-8") as f:
            t = json.load(f)
        t["output"] = output
        t["status"] = status
        t["extra"] = extra
        with open(path, "w", encoding="utf-8") as f:
            json.dump(t, f, ensure_ascii=False, indent=2)

    def rebuild_transcript(self):
        """按 turns 目录重写人读流水，格式与 save() 追加的一致。"""
        d = os.path.join(self.dir, "turns")
        parts = []
        for name in sorted(x for x in os.listdir(d) if x.endswith(".json")):
            try:
                with open(os.path.join(d, name), encoding="utf-8") as f:
                    t = json.load(f)
            except Exception:
                continue
            q = (t.get("prompt") or "").strip()
            if len(q) > 2000:
                q = q[:2000] + "\n\n（已截断）"
            parts.append(
                f"\n## [{t.get('id', '')}] {t.get('agent', '')} · "
                f"{t.get('status', '')} · {t.get('duration_ms', 0)} ms\n\n"
                f"**问：**\n\n{q}\n\n"
                f"**答：**\n\n{(t.get('output') or '').strip()}\n\n"
            )
        with open(os.path.join(self.dir, "transcript.md"), "w", encoding="utf-8") as f:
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
            meta = {}
            try:
                with open(os.path.join(d, "bind.json"), encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception:
                meta = {}
            td = os.path.join(d, "turns")
            count = len([x for x in os.listdir(td) if x.endswith(".json")]) if os.path.isdir(td) else 0
            out.append({
                "run_id": name,
                "title": RunStore._title_for(meta, d, name),
                "topic": meta.get("topic", ""),
                "at": meta.get("at", ""),
                "ts": meta.get("ts", 0),
                "bind": meta.get("bind", {}),
                "turns": count,
            })
            if len(out) >= limit:
                break
        return out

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
            items.append({
                "id": t.get("id", name[:-5]),
                "agent": t.get("agent", ""),
                "status": t.get("status", ""),
                "output": t.get("output", ""),
                "ms": t.get("duration_ms", 0),
                "reason": (t.get("extra") or {}).get("reason", ""),
                "prompt": t.get("prompt", ""),
            })
        return items
