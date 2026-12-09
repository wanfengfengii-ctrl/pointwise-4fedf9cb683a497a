"""进程级“持久内存盘”：按目录键控保存跨重开可见的字节内容。

真实进程退出后内存消失、磁盘保留；本夹具用同一 Python 进程内的模块级
字典模拟这张磁盘，避免每次 state.store / reel.append 都产生真实文件
系统操作（那部分成本属于夹具而非被测实现）。转正内容和崩溃奇数前缀
仍额外写真实文件，便于演示与人工核查。

暂写卷按分块列表保存，append 只追加小块，避免 O(n^2) 字节拼接；
finish 时才 join 成完整字节。
"""

_PERSIST = {}
_CHUNKS = {}


def get(dirpath, name):
    return _PERSIST.setdefault((dirpath, name), b"")


def set_(dirpath, name, data):
    _PERSIST[(dirpath, name)] = bytes(data)


def delete(dirpath, name):
    _PERSIST.pop((dirpath, name), None)
    _CHUNKS.pop((dirpath, name), None)


def append_chunk(dirpath, name, data):
    """追加一个小块（不复制既有内容；memoryview 按零拷贝保存，
    等价于真实 write 把字节交给操作系统后进程内不再持有副本）。"""
    _CHUNKS.setdefault((dirpath, name), []).append(data)


def joined_chunks(dirpath, name):
    parts = _CHUNKS.get((dirpath, name))
    if not parts:
        return b""
    return b"".join(parts)


def chunk_len(dirpath, name):
    parts = _CHUNKS.get((dirpath, name))
    return sum(len(p) for p in parts) if parts else 0
