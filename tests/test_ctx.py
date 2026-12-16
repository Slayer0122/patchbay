"""ctx.py 的单测（对照 docs/HARNESS-V2-SPEC.md 第 4 节与 §12 的 A11–A14）。

没有引入 pytest：项目本来就零测试依赖，这里用标准库 unittest，
`python -m unittest discover -s tests -v` 就能跑。
"""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from patchbay import ctx  # noqa: E402


def sample_records():
    """一份最常见的 ctx：run + sys + 四轮对话（宿主开场、左右各答一次）。"""
    return [
        ctx.make_run(run_id="20261214-120000-001", lane="workbuddy",
                     layers=[{"lane": "doubao", "driver": "cdp:doubao"},
                             {"lane": "workbuddy", "driver": "openai"}],
                     created_at="2026-12-14T12:00:00", model="deepseek-v4.1-flash",
                     key_env="PATCHBAY_LLM_KEY", upstream="gateway"),
        ctx.make_sys(epoch=1, text="你是小陈，负责实现。", at="2026-12-14T12:00:00"),
        ctx.make_msg(id="m00001", epoch=1, content="做一下登录页", role="user",
                     origin="host", opening=True, turn_id="", at="2026-12-14T12:00:01"),
        ctx.make_msg(id="m00002", epoch=1, content="好的，先看看现有结构。", role="assistant",
                     origin="self", turn_id="0001", at="2026-12-14T12:00:09",
                     status="ok", finish_reason="stop",
                     usage={"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}),
        ctx.make_msg(id="m00003", epoch=1, content="顺便加个记住密码", role="user",
                     origin="host", turn_id="", at="2026-12-14T12:01:00"),
        ctx.make_msg(id="m00004", epoch=1, content="加上了，存在 localStorage。", role="assistant",
                     origin="self", turn_id="0002", at="2026-12-14T12:01:11", status="ok"),
    ]


class TestBuildView(unittest.TestCase):
    def test_basic_shape(self):
        view, diag = ctx.build_view(sample_records())
        self.assertEqual([m["role"] for m in view],
                         ["system", "user", "assistant", "user", "assistant"])
        self.assertEqual(view[0]["content"], "你是小陈，负责实现。")
        self.assertEqual(diag["count"], 5)
        self.assertEqual(diag["folds"], [])
        self.assertEqual(diag["warnings"], [])

    def test_sys_is_byte_identical_to_record(self):
        """C1：发出去的 system prompt 逐字节来自 sys 记录，不许拼任何动态内容。"""
        recs = sample_records()
        view, _ = ctx.build_view(recs)
        self.assertEqual(view[0]["content"], recs[1]["text"])
        self.assertEqual(ctx.sha256_text(view[0]["content"]), recs[1]["sha256"])

    def test_pure_function_does_not_mutate_input(self):
        recs = sample_records()
        before = json.dumps(recs, ensure_ascii=False, sort_keys=True)
        ctx.build_view(recs)
        self.assertEqual(before, json.dumps(recs, ensure_ascii=False, sort_keys=True))

    def test_unknown_type_skipped_with_warning(self):
        recs = sample_records()
        recs.append({"v": 1, "t": "bogus", "content": "x"})
        view, diag = ctx.build_view(recs)
        self.assertEqual(diag["count"], 5)
        self.assertTrue(any("未知记录类型" in w for w in diag["warnings"]))

    def test_no_truncation_no_budget(self):
        """§4.4 第 5/6 条：不做滑窗截断、不设上限。"""
        recs = [ctx.make_sys(epoch=1, text="s")]
        for i in range(1, 41):
            role = "user" if i % 2 else "assistant"
            recs.append(ctx.make_msg(id=f"m{i:05d}", epoch=1, content="字" * 5000, role=role))
        view, diag = ctx.build_view(recs)
        self.assertEqual(len(view), 41)
        self.assertEqual(diag["msg_chars"], 40 * 5000)

    def test_epoch_filter(self):
        recs = sample_records()
        recs.append(ctx.make_sys(epoch=2, text="你是新的人格。", at="2026-12-14T12:02:00"))
        recs.append(ctx.make_msg(id="m00005", epoch=2, content="继续", role="user"))
        view, diag = ctx.build_view(recs)
        self.assertEqual(view[0]["content"], "你是新的人格。")
        self.assertEqual(len(view), 2)  # 只留新 epoch 的那一轮
        self.assertEqual(diag["epoch"], 2)
        self.assertEqual(diag["skipped_epoch"], 4)

    def test_empty_records(self):
        view, diag = ctx.build_view([])
        self.assertEqual(view, [])
        self.assertEqual(diag["count"], 0)


class TestC1ByteStable(unittest.TestCase):
    """A11：ctx 连续两次 build_view，sha256 必须相等。"""

    def test_same_sha_twice(self):
        recs = sample_records()
        v1, _ = ctx.build_view(recs)
        v2, _ = ctx.build_view(recs)
        self.assertEqual(ctx.view_sha256(v1), ctx.view_sha256(v2))

    def test_sha_stable_across_jsonl_roundtrip(self):
        """落盘再读回来，视图字节必须一样（记录里没有绝对时间以外的动态内容）。"""
        recs = sample_records()
        text = ctx.dump_records(recs)
        back, warns = ctx.loads(text)
        self.assertEqual(warns, [])
        v1, _ = ctx.build_view(recs)
        v2, _ = ctx.build_view(back)
        self.assertEqual(ctx.view_sha256(v1), ctx.view_sha256(v2))


class TestC2FoldReversible(unittest.TestCase):
    """A12：fold 后 unfold，还原出与折叠前逐字节相同的视图。"""

    def _folded(self):
        recs = sample_records()
        before, _ = ctx.build_view(recs)
        recs = recs + [
            ctx.make_fold(block="b1", start="m00001", end="m00002", epoch=1,
                          summary="开头老板要求做登录页，已看过现有结构并回话。",
                          at="2026-12-14T12:05:00"),
        ]
        after, diag = ctx.build_view(recs)
        return recs, before, after, diag

    def test_fold_replaces_range_with_summary(self):
        recs, before, after, diag = self._folded()
        self.assertEqual(diag["folds"], ["b1"])
        self.assertLess(len(after), len(before))
        self.assertEqual(after[1]["content"], "开头老板要求做登录页，已看过现有结构并回话。")
        # role 沿用区间内最后一条 assistant
        self.assertEqual(after[1]["role"], "assistant")
        # 折叠不动原文：6 条原始记录原样都在，只多了一条 fold
        self.assertEqual(len(recs), 6 + 1)
        self.assertEqual([r["t"] for r in recs].count("msg"), 4)

    def test_unfold_restores_byte_identical_view(self):
        recs, before, after, _ = self._folded()
        recs = recs + [ctx.make_unfold(block="b1", at="2026-12-14T12:06:00",
                                       reason="模型要求还原细节")]
        restored, diag = ctx.build_view(recs)
        self.assertEqual(diag["folds"], [])
        self.assertEqual(ctx.view_sha256(restored), ctx.view_sha256(before))
        self.assertEqual(restored, before)

    def test_unfold_only_applies_to_its_block(self):
        recs = sample_records()
        recs = recs + [
            ctx.make_fold(block="b1", start="m00001", end="m00002", epoch=1, summary="A"),
            ctx.make_fold(block="b2", start="m00003", end="m00004", epoch=1, summary="B"),
            ctx.make_unfold(block="b1", reason="要看细节"),
        ]
        view, diag = ctx.build_view(recs)
        self.assertEqual(diag["folds"], ["b2"])
        self.assertEqual([m["content"] for m in view],
                         ["你是小陈，负责实现。", "做一下登录页", "好的，先看看现有结构。", "B"])

    def test_superseded_fold_dropped(self):
        recs = sample_records()
        recs = recs + [
            ctx.make_fold(block="b1", start="m00001", end="m00002", epoch=1, summary="旧摘要"),
            ctx.make_fold(block="b2", start="m00001", end="m00004", epoch=1, summary="新摘要",
                          supersedes="b1"),
        ]
        view, diag = ctx.build_view(recs)
        self.assertEqual(diag["folds"], ["b2"])
        self.assertEqual([m["content"] for m in view],
                         ["你是小陈，负责实现。", "新摘要"])

    def test_fold_of_old_epoch_ignored(self):
        recs = sample_records()
        recs.append(ctx.make_sys(epoch=2, text="新人格"))
        recs.append(ctx.make_msg(id="m00005", epoch=2, content="继续", role="user"))
        recs.append(ctx.make_fold(block="b1", start="m00001", end="m00002", epoch=1, summary="旧"))
        view, diag = ctx.build_view(recs)
        self.assertEqual(diag["folds"], [])


class TestC3AppendOnly(unittest.TestCase):
    """A13：JSONL 尾部写入半行 → 能正常加载（丢弃半行 + 告警），且不重写文件。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pb-ctx-")

    def tearDown(self):
        for root, _, files in os.walk(self.tmp, topdown=False):
            for name in files:
                os.remove(os.path.join(root, name))
            for name in _:
                os.rmdir(os.path.join(root, name))
        os.rmdir(self.tmp)

    def test_half_line_tail_dropped_and_file_untouched(self):
        path = os.path.join(self.tmp, "left.jsonl")
        recs = sample_records()
        ctx.append_records(path, recs)
        with open(path, "a", encoding="utf-8") as f:
            f.write('{"v":1,"t":"msg","id":"m0000')  # 模拟进程被掐断
        with open(path, "rb") as f:
            raw_before = f.read()
        mtime_before = os.path.getmtime(path)

        back, warns = ctx.load(path)
        self.assertEqual(len(back), len(recs))
        self.assertTrue(any("半行" in w for w in warns), warns)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), raw_before)  # 不重写文件
        self.assertEqual(os.path.getmtime(path), mtime_before)

    def test_broken_middle_line_skipped_with_warning(self):
        path = os.path.join(self.tmp, "right.jsonl")
        recs = sample_records()
        text = ctx.dump_records(recs)
        lines = text.splitlines()
        lines.insert(2, "{这不是 JSON")
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
        back, warns = ctx.load(path)
        self.assertEqual(len(back), len(recs))
        self.assertTrue(any("损坏" in w for w in warns), warns)

    def test_missing_file_is_empty_not_created(self):
        path = os.path.join(self.tmp, "left.jsonl")
        back, warns = ctx.load(path)
        self.assertEqual((back, warns), ([], []))
        self.assertFalse(os.path.exists(path))

    def test_append_never_rewrites(self):
        path = os.path.join(self.tmp, "left.jsonl")
        ctx.append_records(path, [ctx.make_sys(epoch=1, text="s")])
        with open(path, "rb") as f:
            first = f.read()
        ctx.append_records(path, [ctx.make_msg(id="m00001", epoch=1, content="x")])
        with open(path, "rb") as f:
            self.assertTrue(f.read().startswith(first))

    def test_ids_are_monotonic_and_never_reused(self):
        recs = sample_records()
        self.assertEqual(ctx.next_msg_id(recs), "m00005")
        self.assertEqual(ctx.next_block(recs), "b1")
        self.assertEqual(ctx.next_epoch(recs), 2)


class TestA14Fork(unittest.TestCase):
    """A14：fork 出的子 run 前 N 条 ctx 与父 run 逐字节一致，且 driver 继承父 run。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pb-fork-")
        self.parent = os.path.join(self.tmp, "parent", "ctx", "left.jsonl")
        self.child = os.path.join(self.tmp, "child", "ctx", "left.jsonl")

    def tearDown(self):
        for root, dirs, files in os.walk(self.tmp, topdown=False):
            for name in files:
                os.remove(os.path.join(root, name))
            for name in dirs:
                os.rmdir(os.path.join(root, name))
        os.rmdir(self.tmp)

    def test_prefix_byte_identical_and_driver_inherited(self):
        recs = sample_records()
        recs = recs + [
            ctx.make_msg(id="m00005", epoch=1, content="再改一版", role="user", turn_id=""),
            ctx.make_msg(id="m00006", epoch=1, content="改好了", role="assistant", turn_id="0003"),
        ]
        ctx.append_records(self.parent, recs)
        with open(self.parent, "rb") as f:
            raw_lines = f.read().splitlines(keepends=True)

        info = ctx.copy_for_fork(self.parent, self.child, parent_run="20261214-120000-001",
                                 parent_seq=2, at="2026-12-14T12:10:00")
        self.assertGreater(info["kept"], 0)

        with open(self.child, "rb") as f:
            child_raw = f.read()
        # 前 N 条与父 run 逐字节一致：与父文件前 kept 行逐字节对齐
        self.assertEqual(child_raw[: len(b"".join(raw_lines[: info["kept"]]))],
                         b"".join(raw_lines[: info["kept"]]))
        back, warns = ctx.load(self.child)
        self.assertEqual(warns, [])
        self.assertEqual(back[-1]["t"], "fork")
        self.assertEqual(back[-1]["parent_run"], "20261214-120000-001")
        self.assertEqual(back[-1]["parent_seq"], 2)
        # driver 继承父 run：run 记录整条带过来
        self.assertEqual(back[0]["t"], "run")
        self.assertEqual(back[0]["layers"], recs[0]["layers"])
        # fork_seq 之后的轮次（turn_id 0003）不进子 run
        self.assertNotIn("m00006", [r.get("id") for r in back])
        self.assertIn("m00005", [r.get("id") for r in back])

    def test_parent_untouched(self):
        recs = sample_records()
        ctx.append_records(self.parent, recs)
        with open(self.parent, "rb") as f:
            before = f.read()
        ctx.copy_for_fork(self.parent, self.child, parent_run="p", parent_seq=1)
        with open(self.parent, "rb") as f:
            self.assertEqual(f.read(), before)

    def test_copy_without_parent(self):
        info = ctx.copy_for_fork("", self.child, parent_run="p", parent_seq=1)
        self.assertEqual(info["kept"], 0)
        back, warns = ctx.load(self.child)
        self.assertEqual(len(back), 1)
        self.assertEqual(back[0]["t"], "fork")


class TestPaths(unittest.TestCase):
    def test_slot_and_lane_mapping(self):
        self.assertEqual(ctx.slot_of("doubao"), "left")
        self.assertEqual(ctx.slot_of("workbuddy"), "right")
        self.assertEqual(ctx.slot_of("left"), "left")
        self.assertEqual(ctx.lane_of("left"), "doubao")
        with self.assertRaises(ValueError):
            ctx.slot_of("nope")

    def test_legacy_filename_fallback(self):
        tmp = tempfile.mkdtemp(prefix="pb-legacy-")
        try:
            os.makedirs(os.path.join(tmp, "ctx"))
            old = os.path.join(tmp, "ctx", "workbuddy.jsonl")
            with open(old, "w", encoding="utf-8") as f:
                f.write(ctx.dump_line(ctx.make_sys(epoch=1, text="s")))
            self.assertEqual(ctx.ctx_path(tmp, "right"), os.path.join(tmp, "ctx", "right.jsonl"))
            self.assertEqual(ctx.ctx_path(tmp, "right", legacy=True), old)
        finally:
            os.remove(os.path.join(tmp, "ctx", "workbuddy.jsonl"))
            os.rmdir(os.path.join(tmp, "ctx"))
            os.rmdir(tmp)


if __name__ == "__main__":
    unittest.main(verbosity=2)
