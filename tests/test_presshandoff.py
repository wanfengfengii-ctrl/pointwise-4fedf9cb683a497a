import os
import pathlib
import struct
import sys
import tempfile
import tracemalloc
import unittest
import zlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import presshandoff
from fakes import (
    BoundedReel,
    CrashPlan,
    FakeReel,
    FakeSource,
    FakeState,
    ProcessExit,
    build_reel,
    canonical_reel,
)


def new_dir():
    return tempfile.mkdtemp(prefix="ph-")


def reopen(wire, d, plan=None, chunk_size=4096, short_writes=False):
    """模拟进程重开：同一目录重建三个对象，source 从字节流开头重放。"""
    return (
        FakeSource(wire, plan=plan, chunk_size=chunk_size),
        FakeReel(d, plan=plan, short_writes=short_writes),
        FakeState(d),
    )


def receive_resilient(wire, d, plan=None, chunk_size=4096, short_writes=False):
    """在 ack/append 内退出后自动重开续办，直到 receive 正常返回。"""
    plan = plan or CrashPlan()
    result = None
    for _attempt in range(10):
        src, reel, state = reopen(wire, d, plan, chunk_size, short_writes)
        try:
            result = presshandoff.receive(src, reel, state)
        except ProcessExit:
            if not plan.armed:
                continue  # 本卷的唯一一次退出已发生，重开续办
            raise
        if not plan.armed:
            return result, reel, state
    raise AssertionError("重开次数超出预期")


class WireTests(unittest.TestCase):
    def test_signed_span_example(self):
        # 0080 -> -32768，ff7f -> 32767，极差 65535
        wire = build_reel([(1, -32768), (1, 32767)])
        d = new_dir()
        src, reel, state = reopen(wire, d)
        self.assertEqual(presshandoff.receive(src, reel, state), (2, 65535))
        self.assertEqual(reel.committed_bytes(), wire)
        self.assertEqual(state.load(), b"")
        self.assertFalse(os.path.exists(os.path.join(d, "staging.bin")))

    def test_repeats_count_as_points(self):
        wire = build_reel([(32768, -32768), (65535, 100), (1, 100)])
        d = new_dir()
        src, reel, state = reopen(wire, d)
        self.assertEqual(presshandoff.receive(src, reel, state),
                         (32768 + 65535 + 1, 32868))

    def test_canonical_reel(self):
        wire, entries = canonical_reel()
        expected_points = sum(c for c, _ in entries)
        d = new_dir()
        src, reel, state = reopen(wire, d, chunk_size=257)
        result = presshandoff.receive(src, reel, state)
        self.assertEqual(result, (expected_points, 65535))
        self.assertEqual(reel.committed_bytes(), wire)
        # source 被完整消费
        self.assertEqual(src.peek(), (len(wire), b""))
        self.assertEqual(state.load(), b"")

    def test_bad_magic(self):
        wire = b"XXXX" + build_reel([(1, 1)])[4:]
        d = new_dir()
        src, reel, state = reopen(wire, d)
        self.assertIsNone(presshandoff.receive(src, reel, state))
        self.assertEqual(reel.finish_calls, [False])
        self.assertIsNone(reel.committed_bytes())
        self.assertEqual(state.load(), b"")

    def test_illegal_counts_and_limits(self):
        over = [(65535, 1)] * 64 + [(65, 1)]  # 4194305 > 8MiB 点数
        cases = [
            b"PH01" + struct.pack("<I", 0),                         # 0 条
            b"PH01" + struct.pack("<I", 524289),                    # 条数超限
            build_reel([(0, 5)]),                                   # 非正次数
            build_reel(over),                                       # 展开超 8MiB
        ]
        for wire in cases:
            with self.subTest(wire=wire[:8]):
                d = new_dir()
                src, reel, state = reopen(wire, d)
                self.assertIsNone(presshandoff.receive(src, reel, state))
                self.assertEqual(reel.finish_calls, [False])

    def test_boundary_entry_and_point_limits(self):
        boundary = [(65535, 7)] * 64 + [(64, 7)]  # 恰好 MAX_POINTS
        good = build_reel(boundary)
        d = new_dir()
        src, reel, state = reopen(good, d)
        self.assertEqual(presshandoff.receive(src, reel, state),
                         (presshandoff.MAX_POINTS, 0))

        good_n = build_reel([(1, 1)] * presshandoff.MAX_ENTRIES)
        d = new_dir()
        src, reel, state = reopen(good_n, d, chunk_size=33)
        self.assertEqual(presshandoff.receive(src, reel, state),
                         (presshandoff.MAX_ENTRIES, 0))

    def test_truncated(self):
        wire = build_reel([(2, -3), (4, 9)])
        for cut in (1, 4, 7, 8, 11, 12, 15):
            with self.subTest(cut=cut):
                d = new_dir()
                src, reel, state = reopen(wire[:cut], d, chunk_size=5)
                self.assertIsNone(presshandoff.receive(src, reel, state))
                self.assertEqual(state.load(), b"")

    def test_trailing_and_bad_crc(self):
        good = build_reel([(1, 1), (2, 2)])
        bad_crc = good[:-4] + struct.pack("<I", zlib.crc32(good[:-4]) ^ 1)
        d = new_dir()
        src, reel, state = reopen(bad_crc, d)
        self.assertIsNone(presshandoff.receive(src, reel, state))

        trailing = good + b"\x00"
        d = new_dir()
        src, reel, state = reopen(trailing, d)
        self.assertIsNone(presshandoff.receive(src, reel, state))

    def test_empty_source(self):
        d = new_dir()
        src, reel, state = reopen(b"", d)
        self.assertIsNone(presshandoff.receive(src, reel, state))
        self.assertEqual(reel.finish_calls, [False])
        self.assertEqual(state.load(), b"")

    def test_checkpoint_beyond_disk_length_is_rejected(self):
        # state 声称的已落盘偏移越过暂写实际长度：安全拒卷而非崩溃。
        wire = build_reel([(2, 3)])
        d = new_dir()
        src, reel, state = reopen(wire, d, chunk_size=8)
        # 先正常收一个片建立检查点，再人为把 durable 调大并清空暂写。
        cp = presshandoff._Checkpoint.load(state)
        cp.durable = 9999
        cp.stage = presshandoff._ST_ENTRY
        cp.entries_left = 1
        cp.store(state)
        src2 = FakeSource(wire)
        reel2 = FakeReel(d)
        self.assertIsNone(presshandoff.receive(src2, reel2, state))
        self.assertEqual(reel2.finish_calls, [False])
        self.assertEqual(state.load(), b"")

    def test_corrupt_state_raises_value_error(self):
        class BrokenState:
            def load(self):
                return b"\x00\x01"

            def store(self, b):
                pass

        d = new_dir()
        with self.assertRaises(ValueError):
            presshandoff.receive(
                FakeSource(b""), FakeReel(d), BrokenState())


class CrashTests(unittest.TestCase):
    def test_crash_resume_variants_small(self):
        wire = build_reel([(1, -32768), (3, 100), (2, 32767)])
        plans = [
            CrashPlan("append", after=1, append_partial=1),
            CrashPlan("append", after=2, append_partial=37),
            CrashPlan("ack", after=1, ack_effect="before"),
            CrashPlan("ack", after=1, ack_effect="after"),
            CrashPlan("ack", after=3, ack_effect="before"),
        ]
        for plan in plans:
            with self.subTest(plan=(plan.kind, plan.after, plan.ack_effect,
                                    plan.append_partial)):
                d = new_dir()
                result, reel, state = receive_resilient(
                    wire, d, plan=plan, chunk_size=7, short_writes=True)
                self.assertEqual(result, (6, 65535))
                self.assertEqual(reel.committed_bytes(), wire)
                self.assertEqual(state.load(), b"")

    def test_crash_resume_on_canonical_reel(self):
        # 额定大卷只做一次完整续办验证（覆盖 262145 条的全流程）。
        wire, entries = canonical_reel()
        expected_points = sum(c for c, _ in entries)
        d = new_dir()
        plan = CrashPlan("append", after=400, append_partial=123)
        result, reel, state = receive_resilient(
            wire, d, plan=plan, chunk_size=512, short_writes=True)
        self.assertEqual(result, (expected_points, 65535))
        self.assertEqual(reel.committed_bytes(), wire)
        self.assertEqual(state.load(), b"")

    def test_resume_into_truncated_then_good_reel_on_same_disk(self):
        # 重开时设备流提前结束（尚未落盘的尾部缺失）：截断必须拒卷清退，
        # 随后同盘重收一卷好的，验证清退后可以正常续收。
        wire = build_reel([(6, -1000), (9, 1000), (4, 0)])
        d = new_dir()
        plan = CrashPlan("append", after=2, append_partial=3)
        with self.assertRaises(ProcessExit):
            src, reel, state = reopen(wire, d, plan=plan, chunk_size=16)
            presshandoff.receive(src, reel, state)
        reel = FakeReel(d)
        self.assertGreater(reel.length(), 0)

        # 重开但流被截断
        src = FakeSource(wire[:17])
        reel = FakeReel(d)
        state = FakeState(d)
        self.assertIsNone(presshandoff.receive(src, reel, state))
        self.assertEqual(reel.finish_calls, [False])
        self.assertEqual(state.load(), b"")
        self.assertFalse(os.path.exists(os.path.join(d, "staging.bin")))

        # 同盘续收完整卷
        src, reel, state = reopen(wire, d, chunk_size=5)
        self.assertEqual(presshandoff.receive(src, reel, state), (19, 2000))
        self.assertEqual(reel.committed_bytes(), wire)

    def test_resume_into_crc_corrupt_tail(self):
        # 崩溃点之前只落了前缀，重开时设备在未落盘区域给出 CRC 损坏的尾：
        # 必须拒卷，且（本就没有转正卷的）盘上不留暂写与 state。
        good = build_reel([(2, 10), (3, 20), (1, -5)])
        d = new_dir()
        plan = CrashPlan("append", after=1, append_partial=4)
        with self.assertRaises(ProcessExit):
            src, reel, state = reopen(good, d, plan=plan, chunk_size=8)
            presshandoff.receive(src, reel, state)
        prefix_len = FakeReel(d).length()
        self.assertGreater(prefix_len, 0)

        # 仅损坏尚未落盘的部分：前缀字节保持不动
        corrupt = bytearray(good)
        corrupt[-2] ^= 0xFF  # 落在 CRC 区或尾部，确保 CRC 不再匹配
        src = FakeSource(bytes(corrupt))
        reel = FakeReel(d)
        state = FakeState(d)
        self.assertIsNone(presshandoff.receive(src, reel, state))
        self.assertEqual(reel.finish_calls, [False])
        self.assertFalse(os.path.exists(os.path.join(d, "staging.bin")))
        self.assertEqual(state.load(), b"")

    def test_bad_reel_keeps_old_commit_then_good_reel(self):
        first = build_reel([(2, 10), (3, 20)])
        bad = build_reel([(1, 1)], corrupt_crc=True)
        second = build_reel([(5, -7)])
        d = new_dir()

        src, reel, state = reopen(first, d)
        self.assertEqual(presshandoff.receive(src, reel, state), (5, 10))
        self.assertEqual(reel.committed_bytes(), first)

        # 坏卷：None，旧转正内容原样保留
        src, reel, state = reopen(bad, d)
        self.assertIsNone(presshandoff.receive(src, reel, state))
        self.assertEqual(reel.committed_bytes(), first)
        self.assertEqual(state.load(), b"")

        # 同盘续收下一卷，重开读回内容正确
        src, reel, state = reopen(second, d, chunk_size=3)
        self.assertEqual(presshandoff.receive(src, reel, state), (5, 0))
        self.assertEqual(reel.committed_bytes(), second)
        self.assertEqual(state.load(), b"")

    def test_manual_odd_prefix_resume(self):
        wire = build_reel([(6, -1000), (9, 1000)])
        d = new_dir()
        plan = CrashPlan("append", after=1, append_partial=5)
        with self.assertRaises(ProcessExit):
            src, reel, state = reopen(wire, d, plan=plan, chunk_size=16)
            presshandoff.receive(src, reel, state)
        # 盘上确有奇数前缀
        reel = FakeReel(d)
        self.assertGreater(reel.length(), 0)
        src, reel, state = reopen(wire, d)
        self.assertEqual(presshandoff.receive(src, reel, state), (15, 2000))
        self.assertEqual(reel.committed_bytes(), wire)


class ResourceTests(unittest.TestCase):
    def test_memory_budget_under_512kib_growth(self):
        # 预算只约束 receive 实现自身的驻留：先完成全部夹具分配，
        # 再在 receive 调用窗口内单独起 tracemalloc 度量峰值增长。
        wire, entries = canonical_reel()
        expected_points = sum(c for c, _ in entries)
        d = new_dir()
        # BoundedReel 模拟真实流式写文件：运行期不缓存整卷，
        # 这样度量到的峰值增长就是 receive 实现自身的驻留。
        src = FakeSource(wire, chunk_size=4096)
        reel = BoundedReel(d)
        state = FakeState(d)
        tracemalloc.start()
        try:
            base = tracemalloc.get_traced_memory()[0]
            result = presshandoff.receive(src, reel, state)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(result, (expected_points, 65535))
        growth = peak - base
        self.assertLess(growth, 512 * 1024,
                        f"receive 内 tracemalloc 峰值增长 {growth} 字节，"
                        f"超过 512 KiB")

    def test_state_never_exceeds_16kib(self):
        # state 大小是定长检查点，与卷长无关；用小卷高频换 state 即可度量。
        wire = build_reel([(1, -32768), (65535, 32767)])
        d = new_dir()
        max_seen = 0

        class MeasuringState(FakeState):
            def store(self, b):
                nonlocal max_seen
                max_seen = max(max_seen, len(b))
                super().store(b)

        src = FakeSource(wire, chunk_size=5)
        reel = FakeReel(d, short_writes=True)
        state = MeasuringState(d)
        self.assertEqual(presshandoff.receive(src, reel, state)[1], 65535)
        self.assertLessEqual(max_seen, 16 * 1024)
        # 实际只是一个定长头 + <=7B 残片 + <=4KiB CRC 待算缓冲。
        self.assertLessEqual(max_seen, 34 + 7 + 4096)

    def test_short_writes_full_flow(self):
        wire, entries = canonical_reel()
        expected_points = sum(c for c, _ in entries)
        d = new_dir()
        src = FakeSource(wire, chunk_size=4096)
        reel = FakeReel(d, short_writes=True)
        state = FakeState(d)
        self.assertEqual(presshandoff.receive(src, reel, state),
                         (expected_points, 65535))
        self.assertEqual(reel.committed_bytes(), wire)


if __name__ == "__main__":
    unittest.main(verbosity=2)
