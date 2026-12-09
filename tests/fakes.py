"""测试/演示用的假设备：source、reel、state 与卷构造器。

不依赖任何第三方库。崩溃通过抛 ProcessExit（BaseException 子类）模拟
“进程在 ack/append 调用内部被直接终止”，随后用同一目录重新构造三个
对象即模拟重开：暂写与 state 的内容经 tests.persist 的“持久内存盘”
保留（等价于真实磁盘），转正卷与崩溃奇数前缀另写真实文件便于核查。

为避免夹具自身的海量小文件操作成为性能瓶颈（那不属于被测实现的预算），
高频读写只动内存；真实文件操作只发生在崩溃、finish 等低频时刻。
"""

import os
import random
import struct
import zlib

import persist

MAGIC = b"PH01"


class ProcessExit(BaseException):
    """模拟进程在 ack/append 调用内部被直接终止。"""


class CrashPlan:
    """每卷至多一次的退出计划。

    kind: None / 'ack' / 'append'
    after: 第几次该类调用时退出（1 表示第一次）
    ack_effect: 'before' 表示 ack 尚未生效就退出；'after' 表示已生效
    append_partial: append 退出前先写入多少字节（制造盘上奇数前缀）
    """

    def __init__(self, kind=None, after=1, ack_effect="before", append_partial=37):
        self.kind = kind
        self.after = after
        self.ack_effect = ack_effect
        self.append_partial = append_partial
        self.armed = kind is not None

    def _strike(self, kind):
        if not self.armed or kind != self.kind:
            return False
        self.after -= 1
        if self.after > 0:
            return False
        self.armed = False
        return True


class FakeSource:
    """顺序字节流：peek 返回 (绝对偏移, 片)，ack 推进且不可回读。"""

    def __init__(self, data, plan=None, chunk_size=4096):
        self._data = data
        self._pos = 0
        self._plan = plan or CrashPlan()
        self.chunk_size = chunk_size
        self.ack_calls = 0

    def peek(self):
        if self._pos >= len(self._data):
            return self._pos, b""
        end = min(len(self._data), self._pos + self.chunk_size)
        return self._pos, self._data[self._pos:end]

    def ack(self, end):
        if end <= self._pos:
            raise AssertionError("ack 只能向前推进")
        self.ack_calls += 1
        if self._plan._strike("ack"):
            if self._plan.ack_effect == "after":
                self._pos = end  # 已生效
            raise ProcessExit("exit inside ack")
        self._pos = end

    @property
    def pos(self):
        return self._pos


class FakeReel:
    """暂写卷：append 可能短写；finish 原子转正或清退。

    内存按分块追加（无 O(n^2) 拼接），重开时从持久分块恢复。
    """

    def __init__(self, dirpath, plan=None, short_writes=False):
        self._dir = dirpath
        self._tmp = os.path.join(dirpath, "staging.bin")
        self._committed = os.path.join(dirpath, "committed.bin")
        self._plan = plan or CrashPlan()
        self.short_writes = short_writes
        self._short_toggle = 0
        self.append_calls = 0
        self.finish_calls = []
        # 重开时从“持久内存盘”恢复崩溃前已暂写的长度。
        self._len = persist.chunk_len(dirpath, "staging")
        self._closed = False

    def _append_chunk(self, data):
        persist.append_chunk(self._dir, "staging", data)

    def append(self, b):
        if self._closed:
            raise AssertionError("finish 之后不能再 append")
        if not b:
            raise AssertionError("不应 append 空片")
        self.append_calls += 1
        if self._plan._strike("append"):
            partial = min(len(b), max(1, self._plan.append_partial))
            self._append_chunk(b[:partial])
            self._len += partial
            self._write_tmp_file()  # 奇数前缀真实落盘，重开可见
            raise ProcessExit("exit inside append")
        n = len(b)
        if self.short_writes and n > 1:
            # 确定性短写：交替写 1 字节与其余部分。
            self._short_toggle += 1
            k = 1 if self._short_toggle % 2 else n
        else:
            k = n
        self._append_chunk(b[:k])
        self._len += k
        return k

    def _write_tmp_file(self):
        with open(self._tmp, "wb") as fh:
            fh.write(persist.joined_chunks(self._dir, "staging"))

    def length(self):
        return self._len

    def finish(self, ok):
        if self._closed:
            raise AssertionError("同一卷重复 finish")
        self._closed = True
        self.finish_calls.append(ok)
        data = persist.joined_chunks(self._dir, "staging")
        if ok:
            # 原子转正：真实文件 rename 语义。
            with open(self._committed, "wb") as fh:
                fh.write(data)
            if os.path.exists(self._tmp):
                os.remove(self._tmp)
        else:
            if os.path.exists(self._tmp):
                os.remove(self._tmp)
        persist.delete(self._dir, "staging")
        self._len = 0

    def committed_bytes(self):
        if not os.path.exists(self._committed):
            return None
        with open(self._committed, "rb") as fh:
            return fh.read()


class FakeState:
    """字节状态：load 读、store 原子替换，初始为空。"""

    def __init__(self, dirpath):
        self._dir = dirpath
        self._path = os.path.join(dirpath, "state.bin")
        self._buf = persist.get(dirpath, "state")

    def load(self):
        return self._buf

    def store(self, b):
        # 原子换字节语义：整块替换，调用返回后 load 即见新值。
        self._buf = bytes(b)
        persist.set_(self._dir, "state", self._buf)


class BoundedReel:
    """真实文件暂写 reel：append 直接 write 文件句柄。

    字节交给操作系统页缓存，进程内 Python 堆不随卷长增长，这正是
    真实“暂写限盘”设备的行为；重开时以追加模式接续同一文件。
    length() 用文件大小，finish 用 os.replace 原子转正/删除清退。
    """

    def __init__(self, dirpath, plan=None, short_writes=False):
        self._dir = dirpath
        self._tmp = os.path.join(dirpath, "staging.bin")
        self._committed = os.path.join(dirpath, "committed.bin")
        self._plan = plan or CrashPlan()
        self.short_writes = short_writes
        self._short_toggle = 0
        self.append_calls = 0
        self.finish_calls = []
        # 重开时若暂写文件仍在（崩溃奇数前缀），追加接续。
        self._fh = open(self._tmp, "ab+", buffering=0)
        self._fh.seek(0, os.SEEK_END)
        self._len = self._fh.tell()
        self._closed = False

    def append(self, b):
        if self._closed:
            raise AssertionError("finish 之后不能再 append")
        if not b:
            raise AssertionError("不应 append 空片")
        self.append_calls += 1
        if self._plan._strike("append"):
            partial = min(len(b), max(1, self._plan.append_partial))
            self._fh.write(b[:partial])
            self._fh.flush()
            self._len += partial
            raise ProcessExit("exit inside append")
        n = len(b)
        if self.short_writes and n > 1:
            self._short_toggle += 1
            k = 1 if self._short_toggle % 2 else n
        else:
            k = n
        self._fh.write(b[:k])
        self._len += k
        return k

    def length(self):
        return self._len

    def finish(self, ok):
        if self._closed:
            raise AssertionError("同一卷重复 finish")
        self._closed = True
        self.finish_calls.append(ok)
        self._fh.close()
        if ok:
            os.replace(self._tmp, self._committed)
        else:
            os.remove(self._tmp)

    def committed_bytes(self):
        if not os.path.exists(self._committed):
            return None
        with open(self._committed, "rb") as fh:
            return fh.read()


def build_reel(entries, corrupt_crc=False, trailing=b""):
    """按线格式造卷；entries 为 (正次数, i16 值) 序列。"""
    parts = [MAGIC, struct.pack("<I", len(entries))]
    parts.extend(struct.pack("<Hh", repeats, value)
                 for repeats, value in entries)
    body = b"".join(parts)
    crc = zlib.crc32(body) & 0xFFFFFFFF
    if corrupt_crc:
        crc ^= 0xDEADBEEF
    return body + struct.pack("<I", crc) + trailing


def canonical_reel():
    """题定额定卷：首条 (32768,-32768)，后 262144 条各 8 点，末值 32767。"""
    rnd = random.Random(603)
    entries = [(32768, -32768)]
    entries.extend((8, rnd.randint(-32768, 32767)) for _ in range(262144))
    entries[-1] = (8, 32767)
    return build_reel(entries), entries
