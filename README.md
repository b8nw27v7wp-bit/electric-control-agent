# switchboard · 电控智能体 harness

面向工业电控场景的 LLM 智能体运行时。设备侧走 **Modbus TCP / Modbus RTU（串口）**，
形态对标智能家居中枢：用户用自然语言表达意图，中枢把意图翻译成具体回路的读写，
并把所有执行收敛到一条可审计、可拦截、可回读校验的通道上。

这个仓库当前是**规格 + 可运行实现**：接口契约、数据模型、示例配置已定稿，
Mock 链路完整跑通，真实 Modbus TCP/RTU 已接通（RTU 仍需现场串口联调）。

---

## 设计立场

这五条决定了整个目录结构，改动它们之前先改这里。

**1. 模型永远碰不到寄存器。**
LLM 只能调用 Skill；Skill 只能产出 `DeviceCommand`；`DeviceCommand` 只能经
`CommandGateway` 下发。三段之间没有旁路，也没有"为了图方便"的直连。
Skill 的参数是**信号名**（`living_light`），不是设备 id + 点位；
翻译由 `DeviceResolver` 按 `config/signals.yaml` 的白名单完成。

**2. 写操作先过策略，再过硬件。**
量程、互锁、变位频率、并发上限全部在 `CommandGateway` 一处判定，
而不是散落在各个 Skill 里。加一条安全规则不需要碰任何一个 Skill。

**3. 写后必回读。**
继电器板不会告诉你它没吸合。写入后立刻回读比对，不一致按失败处理并进告警，
而不是相信"命令已发出"就等于"状态已改变"。

**4. 急停不走模型。**
急停是确定性代码路径：不进 LLM 决策、不排队、不等待确认。
`CommandGateway.emergency_stop()` 绕过策略引擎的 confirm 判定，只受硬件量程约束。

**5. 状态是缓存，不是事实。**
`ShadowState` 的每条读数都带时间戳与 `quality`。
超过 `stale_after` 的点必须先刷新，才能参与决策或作为 LLM 的上下文。

---

## 分层

```
┌──────────────────────────────────────────────────────────────┐
│  CLI / HTTP                                                     │
├──────────────────────────────────────────────────────────────┤
│  agent/        会话、上下文装配、LLM 循环、工具分发              │
│                只会看到 Skill 目录，看不到设备地址              │
├──────────────────────────────────────────────────────────────┤
│  skills/       面向意图的操作：开关、调光、抄表、场景、急停      │
│                产出 DeviceCommand，不直接下发                    │
├──────────────────────────────────────────────────────────────┤
│  gateway.py    ★ 唯一写入口：策略判定 → 下发 → 回读校验 → 入账   │
├──────────────────────────────────────────────────────────────┤
│  policy/       量程、互锁、变位频率、确认要求、审计日志          │
├──────────────────────────────────────────────────────────────┤
│  state/        ShadowState：带时间戳与陈旧标记的影子状态         │
├──────────────────────────────────────────────────────────────┤
│  devices/      声明式设备档案：点表、类型、缩放、量程、陈旧阈值  │
│                把原始寄存器字 ↔ 有物理意义的工程值互相映射       │
├──────────────────────────────────────────────────────────────┤
│  transport/    Modbus TCP / Modbus RTU / Mock                   │
│                只认 (kind, address, count) → list[int]           │
└──────────────────────────────────────────────────────────────┘
```

数据流（一次"把三号回路关掉"）：

```
用户文本
  → AgentSession 装配上下文（系统提示 + 技能目录 + 影子状态快照）
  → Claude 返回 tool_use: set_switch(target="bedroom_light", on=false)
  → DeviceResolver 解析 bedroom_light → (relay_board_1, relay_3)
  → SetSwitchSkill.run() 产出 DeviceCommand(relay_board_1, relay_3, False)
  → CommandGateway.write()
       ├─ PolicyEngine.evaluate()  → allow / deny / confirm
       ├─ Device.write_point()      → Transport.write(coil, 2, [0])
       ├─ 回读 + 比对
       └─ AuditLog.record() + ShadowState.update()
  → tool_result 回灌给 Claude
  → 最终答复："三号回路已断开，回读确认为 off。"
```

---

## 目录

```
switchboard/
├── README.md
├── CLAUDE.md                       # 给编码助手看的工程约定
├── pyproject.toml
├── config/
│   ├── devices/
│   │   ├── relay_board_8ch.yaml    # 8 路继电器板
│   │   └── energy_meter.yaml       # 三相电表
│   ├── signals.yaml                # 信号别名表：模型说的名字 → (设备, 点)
│   └── policy.yaml                 # 量程 / 互锁 / 频率 / 确认规则
├── docs/
│   ├── architecture.md             # 分层、时序、扩展点
│   ├── harness-plan.md             # 搭建计划：里程碑、任务、测试矩阵、风险
│   ├── device-profile-spec.md      # 设备档案 YAML 规格
│   ├── skill-spec.md               # Skill 契约与风险分级
│   └── policy-spec.md              # 策略规则类型与判定顺序
├── src/switchboard/
│   ├── models.py                   # 全部核心 pydantic 模型
│   ├── errors.py
│   ├── config.py                   # YAML 装载与校验
│   ├── gateway.py                  # ★ CommandGateway
│   ├── transport/
│   │   ├── base.py                 # Transport 协议 + 只认裸寄存器的边界
│   │   ├── mock.py                 # 内存实现（测试与离线演示用）
│   │   ├── _modbus.py              # pymodbus 适配：连接、分发、错误归一化、读重试
│   │   ├── modbus_tcp.py
│   │   └── modbus_rtu.py
│   ├── devices/
│   │   ├── profile.py              # PointSpec 编解码
│   │   ├── device.py               # Device 运行时
│   │   ├── resolver.py             # 信号别名 → (设备, 点)，白名单
│   │   └── registry.py
│   ├── state/
│   │   └── shadow.py
│   ├── policy/
│   │   ├── engine.py
│   │   └── audit.py
│   ├── skills/
│   │   ├── base.py                 # Skill 抽象与工具 schema 导出
│   │   ├── registry.py
│   │   └── builtin/
│   │       ├── switch.py
│   │       ├── meter.py
│   │       └── emergency.py
│   ├── agent/
│   │   ├── llm.py                  # LLMClient 协议 + Anthropic 实现
│   │   ├── context.py
│   │   ├── session.py
│   │   └── loop.py
│   └── cli.py
└── tests/
```

---

## 快速开始

```powershell
pip install -e ".[dev,modbus,llm]"
```

离线跑通一次控制（Mock 传输层，不接硬件）：

```powershell
switchboard devices
switchboard read relay_board_1 relay_3
switchboard set relay_board_1 relay_3 on
switchboard selftest
```

接真实硬件时，把 `config/devices/*.yaml` 里的 `transport` 段改成实际地址即可，
Skill 层与 Agent 层完全不用动。

---

## 关键契约

### 设备档案（节选）

```yaml
id: relay_board_1
transport: { kind: modbus_tcp, host: 192.168.1.50, port: 502, unit_id: 1 }
points:
  relay_3:
    kind: coil
    address: 2
    dtype: bool
    label: 3号照明回路
    writable: true
    min_interval: 500ms        # 继电器机械寿命保护
```

完整规格见 [docs/device-profile-spec.md](docs/device-profile-spec.md)。

### Skill

Skill 是**代码定义的**，不是模型临时生成的。每一个 Skill 都带风险等级：

| 等级 | 含义 | 策略默认行为 |
|---|---|---|
| `READ` | 只读 | 直接放行 |
| `LOW` | 可逆、无物理风险 | 放行，记审计 |
| `MEDIUM` | 有物理后果（如大功率回路合闸） | 放行，但受互锁与量程约束 |
| `HIGH` | 不可逆或影响面大（全站断电） | 要求二次确认 |

### 写入闸口

```python
receipt = await gateway.write(DeviceCommand(
    device_id="relay_board_1",
    point="relay_3",
    value=False,
    actor="agent:session-7f2a",
    reason="用户要求关闭三号回路照明",
))
if receipt.status != "applied":
    ...  # denied / confirm_pending / failed / verify_mismatch
```

`receipt` 一定带 `decision`（命中了哪条规则）、`prev`/`final`（前后值）、`verified`（回读是否一致）。

---

## 本轮边界

已经落地并且跑通的：核心模型、设备档案编解码、Mock 传输层、真实 Modbus
TCP/RTU 传输层（pymodbus 3.x，含串口总线复用与错误归一化）、策略引擎与四类规则、
`CommandGateway`（含回读校验、确认 token、急停路径）、全部内置 Skill、
Agent 循环与工具分发、示例配置、CLI 七个子命令。

`switchboard selftest` 覆盖 7 个环节：初始读取、写后回读、越界拒绝、
跨设备缩放读数、互锁拦截、急停、审计完整性——当前 7/7 通过；`tests/` 57 项全绿。

Modbus TCP 已用进程内 pymodbus 从站做过回环验证：连接、写入、回读校验、
量程拒绝、变位频率拒绝全部走通。RTU 的帧收发与总线复用有单元测试覆盖，
但尚未在真实串口/RS-485 总线上联调。

**还没有实现**（按 `docs/architecture.md` 的优先级顺序填）：

1. `set_scene` 组合场景 Skill（整组命令一次交给 `gateway.write_many()`）
2. 互锁规则的状态订阅（当前按需读取影子状态）
3. 审计日志的持久化后端（当前是内存环形缓冲）
