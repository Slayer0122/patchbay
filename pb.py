"""pb —— Patchbay 命令行入口。

用法：
    python pb.py run --a doubao --b workbuddy --seed "..." --hops 2
    python pb.py check
"""

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

from patchbay import relay  # noqa: E402


def main():
    ap = argparse.ArgumentParser(prog="pb")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="跑一次接力")
    r.add_argument("--a", default="doubao")
    r.add_argument("--b", default="workbuddy")
    r.add_argument("--seed", required=True)
    r.add_argument("--hops", type=int, default=2)
    r.add_argument("--timeout", type=int, default=180)

    c = sub.add_parser("check", help="两个适配器的启动自检")
    c.add_argument("--a", default="doubao")
    c.add_argument("--b", default="workbuddy")

    args = ap.parse_args()

    if args.cmd == "run":
        return relay.run(args.a, args.b, args.seed, args.hops, args.timeout, ROOT)

    if args.cmd == "check":
        for n in (args.a, args.b):
            ad = relay.get_adapter(n)
            ok, why = ad.ready()
            print(f"{n:12s} {'可用' if ok else '不可用':6s} {why}")
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
