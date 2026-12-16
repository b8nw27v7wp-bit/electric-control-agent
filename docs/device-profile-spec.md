# 设备档案规格

一份 YAML 描述一台设备：怎么连、有哪些点、每个点怎么解释。
**加新设备型号不应需要改代码。**

## 顶层结构

```yaml
id: relay_board_1            # 全局唯一，Skill 与策略都按它引用
name: 8路继电器板
word_order: big              # 可选；32 位点的字序，big | little，默认 big
exclusive_write: true        # 可选；本系统是否独占这批寄存器，默认 true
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

## 字序与写入独占

### word_order

```yaml
word_order: big        # big（默认）| little
```

只影响占用两个寄存器的 32 位类型（`int32` / `uint32` / `float32`）：
`big` 表示高字在前，`little` 表示高低字互换。每个寄存器**内部**的字节序
始终按 Modbus 规定的高字节在前，不受此字段影响。

字序写错不会让通信失败，只会让读数差几个数量级。默认 `big` 是多数设备与
Modbus 规范示例的顺序；接新设备时用已知值核对后再改，不要靠猜。
核对入口是 `switchboard read ... --raw` 与 `hardware_check.py --expect-raw`
（见下文「address 与现场核对」）。Mock 传输层的 `initial` 初值预置与 Web 的
`/api/mock/seed` 也按档案 `word_order` 编码，与真实读写走同一套字序规则。

### exclusive_write

```yaml
exclusive_write: false   # 默认 true
```

`true` 表示这批寄存器只有本系统写入。`false` 表示 PLC 等其他主站也可能写同一批点：
写后回读不一致时，状态仍是 `verify_mismatch`（本次写入没有得到确认），
但回执带 `warning`、审计记录带 `warning`、CLI 显示 `[告警]`，不按"设备故障"论处。

这是最小方案：**不做写入权协商，也不做多主站仲裁**。回读值无法区分"本系统写入
未生效"与"另一主站在本系统写完后改写"，所以只能如实降级为告警。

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
    emergency_value: 0       # 可选；急停时写入的值，必须在量程内
    emergency_stop: true     # 可选；false 表示急停不碰这个点（默认 true）
    stale_after: 5s          # 可选；默认 5s
    scale: 1.0               # 可选；工程值 = raw * scale + offset
    offset: 0.0
    unit: kW                 # 可选
```

### address 与现场核对

`address` 是 **0-based 协议地址**，直接作为 Modbus PDU 的起始地址使用，
不是手册里常见的 4xxxx / 3xxxx 展示编号。例如手册写 "40001" 时协议地址是 `0`，
写 "40003" 时是 `2`。同一设备内相同 kind 的地址区间不得重叠。

上电后先只读核对，不要一上来就写：

```powershell
# 打印原始字、地址、kind/dtype、字序与 read_at
switchboard read relay_board_1 relay_3 --raw

# 用已知寄存器核对原始字（可重复给多个点）
.venv/Scripts/python scripts/hardware_check.py --config config \
    --expect-raw energy_meter.power_total=0x0000,0x404C

# 核对解码后的工程值：缩放、量程、字序一起验
.venv/Scripts/python scripts/hardware_check.py --config config \
    --expect energy_meter.voltage_l_n=220.0
```

原始字一致但工程值不一致 → 查 `scale` / `offset` / `word_order`；
原始字本身不一致 → 查 `address`、`kind` 与手册的地址基准。
`hardware_check.py` 默认只读，只有显式给出 `--write` 才会写入，且写入仍经
`CommandGateway` 强制回读；连接、读点或期望值核对失败时不执行写入。
`--risk` 触发确认策略时，先查看返回的 `confirm_pending` 提示，再带
`--confirm-token TOKEN` 重跑（跨进程重放需共享 `SWITCHBOARD_CONFIRM_SECRET`）。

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
| `int32` | 32 | 2 | 默认高字在前；字序由档案级 `word_order` 决定 |
| `uint32` | 32 | 2 | 同上 |
| `float32` | 32 | 2 | IEEE 754；默认高字在前，字序由 `word_order` 决定 |

32 位类型的**字序**由档案级 `word_order` 决定（默认 `big`）；寄存器**内部**
字节序始终为 big-endian。不同厂家不一致，接新设备时先核对再改，见上文
「字序与写入独占」。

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
- `address` 为负
- `address + register_count` 与其他点重叠（同 kind 内）
- `writable: true` 配只读 kind
- `dtype: bool` 配寄存器 kind
- `scale == 0`
- `min_interval` 小于 100ms（低于继电器机械寿命保护下限）
- `emergency_value` 类型与点不符（位点要 bool，寄存器点要数值）
- `emergency_value` 超出 `min_value` / `max_value`
- `emergency_stop: false` 却配置了 `emergency_value`
- `word_order` 不是 `big` / `little`

### 急停安全值

`CommandGateway.emergency_stop()` 会把**全部可写输出**推到安全状态：

| 点类型 | 未配置 `emergency_value` 时 |
|---|---|
| 开关位点（coil） | `false`（断开） |
| 模拟量（holding_register） | `min_value`；未配置则 `0` |

需要特殊语义时显式写 `emergency_value`（如保持型设定值要求回到某个非 0 下限）；
确实不应被急停触碰的点写 `emergency_stop: false`。
