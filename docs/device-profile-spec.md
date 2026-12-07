# 设备档案规格

一份 YAML 描述一台设备：怎么连、有哪些点、每个点怎么解释。
**加新设备型号不应需要改代码。**

## 顶层结构

```yaml
id: relay_board_1            # 全局唯一，Skill 与策略都按它引用
name: 8路继电器板
transport: { ... }           # 见下
points:                      # 点名 → 点定义
  relay_1: { ... }
```

## transport

按 `kind` 分三种形态。

### Modbus TCP

```yaml
transport:
  kind: modbus_tcp
  host: 192.168.1.50
  port: 502
  unit_id: 1
  timeout: 1.0s              # 可选，默认 1s
  retries: 1                 # 可选，默认 1；仅传输层重试
```

### Modbus RTU（串口）

```yaml
transport:
  kind: modbus_rtu
  port: COM3                 # Windows；Linux 为 /dev/ttyUSB0
  baudrate: 9600
  bytesize: 8
  parity: N                  # N / E / O
  stopbits: 1
  unit_id: 17
  timeout: 1.0s
```

### Mock

```yaml
transport:
  kind: mock
  initial:                   # 可选，开机初始值
    relay_1: false
    power_kw: 0.0
```

## points

每个点是 `名称 → 定义`。名称在同一设备内唯一，且**一经发布不要改名**——
审计日志与策略规则都按名字引用。

```yaml
points:
  relay_3:
    kind: coil               # coil | discrete_input | holding_register | input_register
    address: 2               # 从 0 开始的协议地址
    dtype: bool              # 见下表
    label: 3号照明回路        # 人类可读名，进 LLM 上下文
    writable: true           # 可选；默认由 kind 决定
    min_interval: 500ms      # 可选；同点两次写的最小间隔
    min_value: 0             # 可选；写入前量程检查
    max_value: 100
    stale_after: 5s          # 可选；默认 5s
    scale: 1.0               # 可选；工程值 = raw * scale + offset
    offset: 0.0
    unit: kW                 # 可选
```

### kind 与可写性

| kind | 协议语义 | 默认可写 |
|---|---|---|
| `coil` | 可读写位（0x01 读 / 0x05 写） | ✅ |
| `discrete_input` | 只读位（0x02） | ❌ |
| `holding_register` | 可读写字（0x03 读 / 0x06、0x10 写） | ✅ |
| `input_register` | 只读字（0x04） | ❌ |

`writable` 可以在只读 kind 上设 `true` 吗？**不行**，装载时直接报错。
在可写 kind 上设 `false` 是允许的——用于把某个寄存器标成"只观测不干预"。

### dtype 与寄存器占用

| dtype | 位宽 | 寄存器数 | 说明 |
|---|---|---|---|
| `bool` | 1 | — | 仅用于 coil / discrete_input |
| `int16` | 16 | 1 | 有符号 |
| `uint16` | 16 | 1 | 无符号，单寄存器默认 |
| `int32` | 32 | 2 | 高字在前（big-endian word order） |
| `uint32` | 32 | 2 | 同上 |
| `float32` | 32 | 2 | IEEE 754，高字在前 |

字节序与字序在 `docs/architecture.md` 里是待决项——不同厂家不一致。
当前骨架按 big-endian word order 实现，遇到反序设备需要档案级的 `word_order: little` 开关。

### 量程检查发生在什么时候

- **编码前**（`value → raw`）：越界直接抛 `ProfileError`，不产生任何总线流量。
- **解码后**（`raw → value`）：越界不抛错，但把 `quality` 标成 `error` 并在读数里保留原始值。
  现场传感器偶发越界比写入越界常见得多，不应该让整个读取链路崩掉。

## 完整示例

```yaml
id: energy_meter
name: 三相电表
transport:
  kind: modbus_rtu
  port: COM3
  baudrate: 9600
  parity: E
  unit_id: 17
points:
  voltage_l_n:
    kind: input_register
    address: 0
    dtype: uint16
    scale: 0.1
    unit: V
    label: A相电压
    stale_after: 2s
  current_a:
    kind: input_register
    address: 2
    dtype: uint16
    scale: 0.01
    unit: A
    label: A相电流
  power_total:
    kind: holding_register
    address: 100
    dtype: float32
    unit: kW
    label: 总有功功率
  main_breaker:
    kind: coil
    address: 0
    dtype: bool
    label: 总闸
    min_interval: 3s
```

## 校验清单

装载器会拒绝以下档案：

- `id` 重复
- `address + register_count` 与其他点重叠（同 kind 内）
- `writable: true` 配只读 kind
- `dtype: bool` 配寄存器 kind
- `scale == 0`
- `min_interval` 小于 100ms（低于继电器机械寿命保护下限）
