"""实演：拒坏留旧、好卷转正、重开读回，以及 ack/append 内退出后续办。

退出码非零表示有检查失败。所有设备均为 tests/fakes.py 里的内存/文件夹具，
不依赖第三方库，且不读取任何外部数据。
"""

import os
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent / "tests"))

import presshandoff
from fakes import (
    BoundedReel,
    CrashPlan,
    FakeReel,
    FakeSource,
    FakeState,
    ProcessExit,
    build_reel,
)


def main():
    failures = []

    def check(name, cond, detail=""):
        status = "PASS" if cond else "FAIL"
        print(f"[{status}] {name} {detail}")
        if not cond:
            failures.append(name)

    # 自检开关：注入一个必失败检查，用于核实失败会以非零退出码传播。
    if os.environ.get("PH_DEMO_FORCE_FAIL") == "1":
        check("注入失败(验证非零退出)", False)

    workdir = tempfile.mkdtemp(prefix="ph-demo-")
    print(f"工作目录（模拟同一块盘）: {workdir}\n")

    # ---- 1. 题给符号例：0080 ff7f -> (2, 65535)，i16 原样转正 ----
    sample = build_reel([(1, -32768), (1, 32767)])
    src = FakeSource(sample)
    reel = FakeReel(workdir)
    state = FakeState(workdir)
    result = presshandoff.receive(src, reel, state)
    check("符号例 0080ff7f", result == (2, 65535), f"-> {result}")
    check("好卷字节原样转正", reel.committed_bytes() == sample)
    first_commit = reel.committed_bytes()

    # ---- 2. 各类坏卷：返回 None，旧转正内容原样保留 ----
    bad_cases = {
        "坏魔数": b"NOPE" + sample[4:],
        "条数为0": b"PH01" + (0).to_bytes(4, "little"),
        "非正次数": build_reel([(0, 5)]),
        "截断": sample[:-3],
        "尾随字节": sample + b"\x00",
        "错CRC": build_reel([(1, 1), (2, 2)], corrupt_crc=True),
    }
    for label, wire in bad_cases.items():
        src = FakeSource(wire, chunk_size=5)
        reel = FakeReel(workdir)
        state = FakeState(workdir)
        got = presshandoff.receive(src, reel, state)
        check(f"拒卷-{label}", got is None, f"-> {got}")
        check(f"留旧-{label}", reel.committed_bytes() == first_commit)
        check(f"清state-{label}", state.load() == b"")

    # ---- 3. 同盘续收一卷好的，重开读回内容正确 ----
    next_reel = build_reel([(5, -7), (3, 42)])
    src = FakeSource(next_reel, chunk_size=3)
    reel = FakeReel(workdir)
    state = FakeState(workdir)
    result = presshandoff.receive(src, reel, state)
    check("同盘续收好卷", result == (8, 49), f"-> {result}")
    check("重开读回字节一致", reel.committed_bytes() == next_reel)

    # ---- 4. append 内退出（带奇数前缀），重开续办成功 ----
    wire = build_reel([(6, -1000), (9, 1000), (2, 0)])
    plan = CrashPlan("append", after=2, append_partial=7)
    try:
        src = FakeSource(wire, plan=plan, chunk_size=16)
        reel = BoundedReel(workdir, plan=plan)
        state = FakeState(workdir)
        presshandoff.receive(src, reel, state)
        check("append 内退出", False, "未触发退出")
    except ProcessExit:
        odd_len = BoundedReel(workdir).length()
        print(f"[INFO] append 内退出，盘上奇数前缀 {odd_len} 字节")
        # 重开：同目录重建三对象，source 从头重放
        src = FakeSource(wire)
        reel = BoundedReel(workdir)
        state = FakeState(workdir)
        result = presshandoff.receive(src, reel, state)
        check("重开续办成功", result == (17, 2000), f"-> {result}")
        check("续办后转正一致", reel.committed_bytes() == wire)
        check("续办后 state 清空", state.load() == b"")

    # ---- 5. ack 内退出（已生效/未生效两种语义各一）----
    for effect in ("before", "after"):
        wire2 = build_reel([(3, -32768), (4, 32767)])
        plan = CrashPlan("ack", after=2, ack_effect=effect)
        try:
            src = FakeSource(wire2, plan=plan, chunk_size=7)
            reel = FakeReel(workdir, plan=plan)
            state = FakeState(workdir)
            presshandoff.receive(src, reel, state)
        except ProcessExit:
            src = FakeSource(wire2)
            reel = FakeReel(workdir)
            state = FakeState(workdir)
            result = presshandoff.receive(src, reel, state)
            check(f"ack 退出({effect})重开续办",
                  result == (7, 65535), f"-> {result}")

    print()
    if failures:
        print(f"演示失败 {len(failures)} 项: {failures}")
        return 1
    print("全部检查通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
