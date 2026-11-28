"""回合对象与适配器基类。"""

import time
from dataclasses import dataclass, field


@dataclass
class Turn:
    id: str
    agent: str
    prompt: str
    output: str
    status: str          # ok / timeout / error / interrupted
    started_at: str
    ended_at: str
    duration_ms: int
    raw_ref: str = ""
    extra: dict = field(default_factory=dict)


class Adapter:
    name = "base"

    def ask(self, prompt: str, timeout: int = 120, on_progress=None, should_stop=None) -> Turn:
        raise NotImplementedError

    @staticmethod
    def now() -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%S")
