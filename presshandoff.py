"""轧机试验员换进程续卷：presshandoff.receive(source, reel, state)。

卷的线格式（全部小端）：
    b"PH01"
    u32 条数 N，1 <= N <= 524288
    N * (u16 正次数 count, i16 采样值 value)
    u32 CRC32（覆盖此前全部字节，初始值为 0）

展开后的采样总点数 sum(count) 不得超过 4194304（即 8 MiB i16）。
坏魔数、非法计数（含 count == 0）、超限、截断、CRC 之后有尾随字节或
CRC 错误，一律返回 None，保留转正卷的旧内容，并清理暂写与 state。

source 只能顺序推进：peek() -> (绝对偏移, 片)，空片表示流末；
ack(end) 丢弃 [当前偏移, end)，不可回读。每次 receive 只处理一卷，
成功后暂写与 state 清空，同一个盘可以继续收后续卷。

解析全程流式且驻留有界（与卷长无关）：定长字段直接在原始片上
unpack（零整片拷贝），维护一个 <=7 字节的跨片残片 slot 和一个
<=4 KiB 的 CRC 待算缓冲 crc_buf（批量入账，避免逐条 crc32 调用）。
恢复点以定长结构原子写入 state，可在 ack/append 内任意一次退出后续办。
"""

import struct
import zlib

MAGIC = b"PH01"
MAX_ENTRIES = 524288          # u32 条数上限
MAX_POINTS = 4 * 1024 * 1024  # 展开 <= 8 MiB i16

_STATE_MAGIC = b"PHS1"
# 解析阶段：8 字节定长头 -> 每条 4 字节 -> 4 字节 CRC -> 收束
_ST_HEADER = 0
_ST_ENTRY = 1
_ST_CRC = 2
_ST_DONE = 3

# checkpoint 定长头（其后跟两段有界字节：残片 <8B、CRC 待算缓冲 <=4KiB）：
# 魔数4 B H(阶段) I(已落盘偏移) I(CRC) I(剩余条数) I(总点数)
# i(最小值) i(最大值) B(残片长度) H(待算缓冲长度)
_CP_FMT = "<4sHIIIIiiBH"
_CP_SIZE = struct.calcsize(_CP_FMT)  # 34
_CP_VMIN_INIT = 0x7FFFFFFF
_CP_VMAX_INIT = -0x80000000
_MAX_PENDING_CRC = 4096


class _Checkpoint:
    __slots__ = (
        "stage", "durable", "crc", "entries_left", "total_points",
        "vmin", "vmax", "leftover", "_pending_crc",
    )

    def __init__(self):
        self.stage = _ST_HEADER
        self.durable = 0
        self.crc = 0
        self.entries_left = 0
        self.total_points = 0
        self.vmin = _CP_VMIN_INIT
        self.vmax = _CP_VMAX_INIT
        self.leftover = b""
        self._pending_crc = b""

    def store(self, state):
        body = struct.pack(
            _CP_FMT,
            _STATE_MAGIC,
            self.stage,
            self.durable,
            self.crc,
            self.entries_left,
            self.total_points,
            self.vmin,
            self.vmax,
            len(self.leftover),
            len(self._pending_crc),
        )
        state.store(body + self.leftover + self._pending_crc)

    @classmethod
    def load(cls, state):
        raw = state.load()
        if not raw:
            return cls()
        if len(raw) < _CP_SIZE:
            raise ValueError("presshandoff: state 长度非法")
        (
            magic, stage, durable, crc, entries_left, total_points,
            vmin, vmax, leftover_len, pending_len,
        ) = struct.unpack(_CP_FMT, raw[:_CP_SIZE])
        if magic != _STATE_MAGIC:
            raise ValueError("presshandoff: state 魔数非法")
        if leftover_len >= 8 or pending_len > _MAX_PENDING_CRC:
            raise ValueError("presshandoff: state 缓冲长度非法")
        lo = _CP_SIZE
        leftover = raw[lo:lo + leftover_len]
        lo += leftover_len
        pending_crc = raw[lo:lo + pending_len]
        if len(leftover) != leftover_len or len(pending_crc) != pending_len:
            raise ValueError("presshandoff: state 字节被截断")
        cp = cls()
        cp.stage = stage
        cp.durable = durable
        cp.crc = crc
        cp.entries_left = entries_left
        cp.total_points = total_points
        cp.vmin = vmin
        cp.vmax = vmax
        cp.leftover = leftover
        cp._pending_crc = pending_crc
        return cp


def _reject(reel, state):
    """坏卷：清退暂写、清空 state，保留转正卷旧内容。"""
    reel.finish(False)
    state.store(b"")
    return None


def _feed(cp, data):
    """把一段已落盘字节喂给流式解析器。

    双缓冲设计，总驻留字节有界（4 KiB + 7 B），不随卷长增长：
      * slot:      当前尚未凑齐一个定长字段的残片（<=7 B），跨片保留；
      * crc_buf:   已完整解析、等待批量入账 CRC 的字段（<=4096 B）。
    非法立即返回错误字符串。
    """
    stage = cp.stage
    crc = cp.crc
    entries_left = cp.entries_left
    total_points = cp.total_points
    vmin = cp.vmin
    vmax = cp.vmax

    slot = bytearray(cp.leftover)
    crc_buf = bytearray(cp._pending_crc)
    pos = 0
    n = len(data)

    def _flush_crc():
        nonlocal crc
        if crc_buf:
            crc = zlib.crc32(crc_buf, crc)
            del crc_buf[:]

    while True:
        if stage == _ST_HEADER:
            need = 8
            if len(slot) < need:
                take = need - len(slot)
                if pos + take > n:
                    slot.extend(data[pos:n])
                    break
                slot.extend(data[pos:pos + take])
                pos += take
            if slot[:4] != MAGIC:
                return "bad magic"
            count = struct.unpack_from("<I", slot, 4)[0]
            if not 1 <= count <= MAX_ENTRIES:
                return "illegal entry count"
            crc = zlib.crc32(slot, crc)
            del slot[:]
            entries_left = count
            stage = _ST_ENTRY
        elif stage == _ST_ENTRY:
            need = 4
            if len(slot) < need:
                take = need - len(slot)
                if pos + take > n:
                    slot.extend(data[pos:n])
                    break
                slot.extend(data[pos:pos + take])
                pos += take
            repeats, value = struct.unpack_from("<Hh", slot, 0)
            if repeats == 0:
                return "non-positive repeat count"
            if total_points + repeats > MAX_POINTS:
                return "expanded size over limit"
            total_points += repeats
            if value < vmin:
                vmin = value
            if value > vmax:
                vmax = value
            entries_left -= 1
            # 完整条目进 CRC 待算缓冲，满 4 KiB 批量入账。
            crc_buf.extend(slot)
            del slot[:]
            if len(crc_buf) >= 4096:
                _flush_crc()
            if entries_left == 0:
                stage = _ST_CRC
        elif stage == _ST_CRC:
            need = 4
            if len(slot) < need:
                take = need - len(slot)
                if pos + take > n:
                    slot.extend(data[pos:n])
                    break
                slot.extend(data[pos:pos + take])
                pos += take
            # 先把全部完整条目入账，再读 CRC 字段（其自身不参与校验）。
            _flush_crc()
            want = struct.unpack_from("<I", slot, 0)[0]
            del slot[:]
            if want != crc & 0xFFFFFFFF:
                return "crc mismatch"
            stage = _ST_DONE
        else:
            # CRC 之后还有任何字节都是尾随数据
            if pos < n:
                return "trailing bytes"
            break

    cp.stage = stage
    cp.crc = crc
    cp.entries_left = entries_left
    cp.total_points = total_points
    cp.vmin = vmin
    cp.vmax = vmax
    cp.leftover = bytes(slot)
    cp._pending_crc = bytes(crc_buf)
    if len(cp.leftover) >= 8:
        return "internal: leftover too large"
    return None


def receive(source, reel, state):
    """收完并校验一卷。成功原子转正并返回 (点数, 极差)，失败返回 None。"""
    cp = _Checkpoint.load(state)

    # state 声称的已落盘偏移不能越过暂写实际长度（外部异常时安全拒卷）。
    disk_len = reel.length()
    if disk_len < cp.durable:
        return _reject(reel, state)

    while True:
        off, chunk = source.peek()
        if not chunk:
            break  # 流末

        # 已在检查点里解析过的字节只负责跳过，绝不重复 append/ack。
        if off >= cp.durable:
            end = off + len(chunk)
            if end <= disk_len:
                # 崩溃前已暂写但未解析（盘上奇数前缀）：直接喂解析器。
                err = _feed(cp, chunk)
            else:
                # 先把盘上已暂写的前缀补齐解析，再 append 新字节。
                if disk_len > off:
                    err = _feed(cp, chunk[:disk_len - off])
                    if err is not None:
                        return _reject(reel, state)
                append_part = chunk[disk_len - off:]

                view = memoryview(append_part)
                written = 0
                while written < len(view):
                    w = reel.append(view[written:])
                    if not isinstance(w, int) or w <= 0:
                        return _reject(reel, state)
                    written += w
                    disk_len += w

                err = _feed(cp, append_part)
            if err is not None:
                return _reject(reel, state)

            cp.durable = end
            # 先原子换 state，再 ack；ack 内退出也不会丢已落盘进度。
            cp.store(state)
            source.ack(end)
            continue

        if off + len(chunk) <= cp.durable:
            # 整个片都在已解析区间内（ack 内退出后的重复片），跳过即可。
            source.ack(off + len(chunk))
        else:
            # 片与已解析区间部分重叠：跳过前缀，余下部分下一轮再取。
            source.ack(cp.durable)

    # 流末：结构必须完整收束，残片为空，且暂写长度与检查点一致。
    if cp.stage != _ST_DONE or cp.leftover or reel.length() != cp.durable:
        return _reject(reel, state)

    points = cp.total_points
    spread = cp.vmax - cp.vmin
    # 好卷原子转正（i16 原样，不做任何重编码），随后清退暂写与 state。
    reel.finish(True)
    state.store(b"")
    return points, spread
