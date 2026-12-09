# presshandoff — 换进程续卷接收器

实现 `presshandoff.receive(source, reel, state)`：把轧机试验员顺序推来的
一卷字节流收完、校验，好卷原子转正并返回 `(点数, 极差)`；任何坏卷返回
`None` 并保留转正卷旧内容。接收过程中进程可能在 `ack` 或 `append` 内
退出至多一次（退出可能已生效、盘上可能落了奇数前缀），重开同一组设备
对象后能从 `state` 续办。

## 卷线格式（全小端）

| 字段 | 编码 | 约束 |
| --- | --- | --- |
| 魔数 | `b"PH01"` | 不符即坏魔数 |
| 条数 | u32 | `1 <= N <= 524288` |
| 条目 ×N | u16 次数 + i16 值 | 次数必须为正（1..65535） |
| CRC | u32 CRC32 | 覆盖魔数到最后一条，初始值 0，CRC 字段自身不计入 |

展开点数 `sum(次数)` 必须 `<= 4194304`（8 MiB i16）。坏魔数、非法计数、
超限、截断、CRC 后尾随字节、CRC 不符一律拒卷。符号按 i16 原样解释：
条目字节 `0080 ff7f` 对应 `-32768, 32767`，两点极差 `65535`。

## 设备契约

- `source.peek() -> (绝对偏移, <=4096B 片)`，空片表示流末；
  `source.ack(end)` 丢弃 `[当前偏移, end)`，不可回读。
- `reel.append(b) -> 正实写量`（可能短写）、`reel.length()`、
  `reel.finish(ok)`（`True` 原子转正，`False` 清退暂写）。
- `state.load() / state.store(b)`：读 / 原子换整块字节，初始为空。

## 续办与资源设计

- **定长字段流式解析**：头 8B、条目 4B、CRC 4B 都在原始片上
  `struct.unpack_from`，不复制整片。
- **双缓冲有界驻留**：`slot`（跨片残片，<8B）+ `crc_buf`（已完整解析、
  待批量算 CRC 的字段，<=4KiB）。缓冲大小不随卷长增长；额定 26 万条卷
  在 `receive` 窗口内 tracemalloc 峰值增长实测约 22 KiB（预算 512 KiB）。
- **检查点先于 ack**：每个片先 `state.store` 再 `source.ack`。ack 内退出
  时重放的片会按检查点偏移跳过，不重复 append；append 内退出留下的盘上
  奇数前缀会先补齐解析再续 append。
- **state 有界**：定长头 34B + 残片 <8B + CRC 待算缓冲 <=4KiB，远低于
  16 KiB 上限。
- 好卷 `finish(True)` 转正（i16 字节原样，不重编码），随后清空暂写与
  state，同一盘可继续收后续卷；坏卷 `finish(False)` 清退，转正旧卷不动。

## 目录

- `presshandoff.py`：被测实现，仅用标准库。
- `tests/fakes.py`：`FakeSource` / `FakeReel` / `BoundedReel` /
  `FakeState` 夹具、卷构造器与额定卷 `canonical_reel()`。
- `tests/persist.py`：夹具用的进程级“持久内存盘”，模拟跨重开的磁盘内容。
- `tests/test_presshandoff.py`：20 个 unittest，覆盖线格式、全部坏卷类、
  边界值、ack/append 退出续办、奇数前缀、留旧续收、内存与 state 预算。
- `demo.py`：实演拒坏留旧、同盘续收、重开读回与崩溃续办；
  设 `PH_DEMO_FORCE_FAIL=1` 可核实失败以退出码 1 传播。

## 运行

```
python3 -B -m unittest discover -s tests   # verify，失败退出码非零
python3 -B demo.py                          # demo，全部通过退出码 0
```

运行清单见 `.pointwise-runtime.json`（v1 / cli，无 setup 步骤）。
