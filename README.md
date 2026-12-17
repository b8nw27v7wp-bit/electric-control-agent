# switchboard · 电控智能体 harness

面向工业电控场景的 LLM 智能体运行时。设备侧走 **Modbus TCP / Modbus RTU（串口）**，
形态对标智能家居中枢：用户用自然语言表达意图，中枢把意图翻译成具体回路的读写，
并把所有执行收敛到一条可审计、可拦截、可回读校验的通道上。

这个仓库当前是**规格 + 可运行实现**：接口契约、数据模型、示例配置已定稿，
Mock 链路完整跑通，Modbus TCP/RTU 协议实现完成（TCP 有进程内回环与真实协议模拟，
两者均尚未在真机现场验收）。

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
`CommandGateway.emergency_stop()` 跳过设备状态、互锁、频率与确认判定，
只保留静态可写性与量程检查；设备离线或读数异常时不拦截，由执行层如实返回失败。
急停覆盖**全部可写输出**：开关位点断开，模拟量回到安全值（档案 `emergency_value`，
未配置时取 `min_value`，再退回 0）；个别点可用 `emergency_stop: false` 排除。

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

数据流（一次"把新风机房 1# 新风机组关掉"）：

```
用户文本
  → AgentSession 装配上下文（系统提示 + 技能目录 + 影子状态快照）
  → Claude 返回 tool_use: set_switch(target="fresh_air_unit_1_enable", on=false)
  → DeviceResolver 解析 fresh_air_unit_1_enable → (fresh_air_plant, fresh_air_unit_1_enable)
  → SetSwitchSkill.run() 产出 DeviceCommand(fresh_air_plant, fresh_air_unit_1_enable, False)
  → CommandGateway.write()
       ├─ PolicyEngine.evaluate()  → allow / deny / confirm
       ├─ Device.write_point()      → Transport.write(coil, 0, [0])
       ├─ 回读 + 比对
       └─ AuditLog.record() + ShadowState.update()
  → tool_result 回灌给 Claude
  → 最终答复："1# 新风机组已关闭，回读确认为 off。"
```

---

## 目录

```
switchboard/
├── README.md
├── CLAUDE.md                       # 给编码助手看的工程约定
├── pyproject.toml
├── config/
│   ├── devices/                    # 8 个医院机房设备档案（Mock 初值/点表）
│   │   ├── chiller_plant.yaml      # 冷冻机房
│   │   ├── dhw_plant.yaml          # 生活热水机房
│   │   ├── fresh_air_plant.yaml    # 新风机房
│   │   ├── heating_plant.yaml      # 锅炉机房
│   │   ├── heat_exchanger_plant.yaml # 板换机房
│   │   ├── medical_gas_plant.yaml  # 医用气体机房
│   │   ├── power_distribution_room.yaml # 配电房
│   │   └── water_pump_room.yaml    # 给水机房
│   ├── signals.yaml                # 信号别名表：模型说的名字 → (设备, 点)
│   ├── policy.yaml                 # 量程 / 互锁 / 频率 / 确认规则
│   ├── scenes.yaml                 # 场景：一组信号 → 目标值
│   ├── llm.yaml                    # 模型提供方（key 只从环境变量读）
│   └── runtime.yaml                # 状态刷新 / 审计 / Web 监听
├── docs/
│   ├── architecture.md             # 分层、时序、扩展点
│   ├── harness-plan.md             # 搭建计划：里程碑、任务、测试矩阵、风险
│   ├── advance-plan.md             # 推进排期：M6 收尾、真机接入与 v1 交付
│   ├── completion-plan.md          # 第一版完善计划（P1/P2，已关闭）
│   ├── completion-plan-2.md        # 第二版完善计划（R1–R10）
│   ├── completion-plan-3.md        # 第三版：完成度评估与离线收口（C1–C7）
│   ├── p1-runbook.md               # P1 现场接入执行手册
│   ├── p1-checklist.md             # P1.1–P1.6 逐项执行清单
│   ├── ops-runbook.md              # 安装、启停、审计、故障与回滚
│   ├── v1-delivery-review.md       # 对照 v1 完成定义的交付评审
│   ├── acceptance-record-template.md
│   ├── field/                      # 现场接入包、模拟演练与证据
│   ├── qa-suite.md                 # 模拟问答库：真实模型 × Mock 设备的对话回归
│   ├── device-profile-spec.md      # 设备档案 YAML 规格
│   ├── skill-spec.md               # Skill 契约与风险分级
│   ├── policy-spec.md              # 策略规则类型与判定顺序
│   ├── test-cases.md               # 测试用例（按模块编号，含现场未覆盖项）
│   └── security-testing.md         # 安全性测试报告（用例、发现与残余风险）
├── qa/
│   └── library.yaml                # 模拟问答库：真实模型 × Mock 设备的回归语料
├── scripts/
│   ├── qa_suite.py                 # 问答库跑分器（--dry-run 只校验语料）
├── src/switchboard/
│   ├── models.py                   # 全部核心 pydantic 模型
│   ├── errors.py
│   ├── config.py                   # YAML 装载与校验
│   ├── settings.py                 # llm.yaml / runtime.yaml 模型与装载
│   ├── gateway.py                  # ★ CommandGateway
│   ├── server.py                   # HTTP API + 静态页面托管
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
│   │   ├── shadow.py               # 影子状态 + 变更监听器
│   │   ├── stream.py                # ShadowBroadcaster：SSE 订阅分发
│   │   └── poller.py               # 后台按周期刷新影子状态
│   ├── policy/
│   │   ├── engine.py
│   │   └── audit.py
│   ├── skills/
│   │   ├── base.py                 # Skill 抽象与工具 schema 导出
│   │   ├── registry.py
│   │   └── builtin/
│   │       ├── switch.py
│   │       ├── meter.py
│   │       ├── scene.py
│   │       └── emergency.py
│   ├── agent/
│   │   ├── llm.py                  # LLMClient 协议 + Anthropic 实现
│   │   ├── openai_compat.py        # OpenAI 兼容适配器（多厂商）
│   │   ├── factory.py              # 按 llm.yaml 构造客户端
│   │   ├── context.py
│   │   ├── session.py
│   │   └── loop.py
│   ├── web/                        # Vue 3 + Vite 构建产物（FastAPI 静态托管）
│   └── cli.py
├── frontend/                       # Web 源码：Vue 3 + TypeScript + Vite + Vitest
├── scripts/
│   ├── check.py                    # 一条命令跑完 pytest → ruff → mypy（--full 加 selftest）
│   ├── sim_device.py               # 把设备档案跑成真实 Modbus TCP 从站（离线演练）
│   ├── field_rehearsal.py          # 模拟器 + 验收工具的一条命令离线演练
│   ├── hardware_check.py           # 现场验收：读点核对、可选写入与急停（默认只读）
│   ├── word_order_probe.py         # 只读核对 32 位点 big/little 字序
│   ├── soak.py                     # 稳定性浸泡：Task / 内存 / 审计轮转采样
│   └── archive_release.py          # 交付归档 + SHA256 manifest
├── uv.lock                         # 依赖锁定
└── tests/                          # 880 项（879 passed + 1 skipped）：Mock + 真实 TCP 模拟 + 假串口
```

---

## 快速开始

```powershell
pip install -e ".[dev,modbus,llm,llm-openai,http,weather]"
```

离线跑通一次控制（Mock 传输层，不接硬件）：

```powershell
switchboard devices
switchboard read power_distribution_room power_monitor_power_total
switchboard set fresh_air_plant air_valve_1_setpoint 50
switchboard selftest
switchboard audit                   # 当前进程内存里的最近 50 条
switchboard audit --file audit/audit.jsonl --tail 20
switchboard audit --file audit/audit.jsonl --since 2026-12-08T00:00:00Z --json
switchboard audit --file audit/audit.jsonl --export audit/export.jsonl
switchboard set fresh_air_plant air_valve_1_setpoint 50 --risk high   # 触发二次确认规则
switchboard set fresh_air_plant air_valve_1_setpoint 60 --dry-run     # 只预演策略判定，不写硬件
switchboard policy check            # 装载并校验 policy.yaml（不连接设备）
switchboard models                  # 查看已配置的模型提供方
switchboard chat                    # 用默认 provider 对话（需要真实厂商 key）
python scripts/qa_suite.py --dry-run        # 校验模拟问答库语料，不联网
python scripts/qa_suite.py --json qa/report.json   # 真实模型跑一遍电控问答库
switchboard serve                   # Web 界面，默认 http://127.0.0.1:8080/
```

天气调温与定时任务（详见 [`docs/scheduling-weather.md`](docs/scheduling-weather.md)）：

```powershell
# 对话示例：每天早上 8 点根据宁波市海曙区天气调整新风机房送风温度
# Agent 调 create_schedule 后任务为待批准状态，不会直接执行
switchboard schedule list            # 查看任务、批准状态、下次执行时间
switchboard schedule plan [--preview] # 按 weather.yaml 的 auto_plan 规划待批准天气任务
switchboard schedule approve TASK_ID # 人工批准；之后 serve 运行时到点无人值守执行
switchboard schedule cancel TASK_ID  # 取消任务并作废授权
```

- 天气配置在 `config/weather.yaml`（地点固定宁波市海曙区；默认 Open-Meteo，可用 `provider.kind: mock` 离线演示；`display` 控制对话框右上角天气徽标，`auto_plan` 控制自动任务规划模板）。
- `GET /api/weather` 提供当前天气（上游失败为 200 + `available=false`）；对话框头部右上角显示天气状况、当前气温与当天高低温。
- `serve` 启动时若 `runtime.yaml` 的 `scheduler.auto_plan_weather` 与 `weather.yaml` 的 `auto_plan.enabled` 均为真，会幂等创建一条**待人工批准**的天气调温任务；也可用 `POST /api/schedules/plan`、`switchboard schedule plan`、Web 面板「规划天气任务」或 Agent `plan_weather_schedule` 触发，绝不自动批准。
- Web 页面的「定时任务」面板（位于对话与审计之间）轮询 `GET /api/schedules`，展示批准状态、计划、下次/最近执行与到期信息，支持批准/续期/重新批准、取消与展开执行记录；急停闩锁生效时禁用批准，调度器未运行时给出提示。
- 温度设定点为 `fresh_air_plant.fresh_air_unit_1_temp_setpoint`（信号 `fresh_air_unit_1_temp_setpoint`，现场 18..28℃）。
- 调度器只在 `switchboard serve` 运行时执行；部署时应让 `serve` 作为后台服务常驻。
- 无人值守授权绑定批准时的确认策略指纹与急停代次；策略确认规则变化或急停后自动失效，需要重新批准。
- 新接口：`GET /api/weather`、`POST /api/schedules/plan`、`GET /api/schedules`、`GET /api/schedules/{id}/runs`、`POST /api/schedules/{id}/approve`、`DELETE /api/schedules/{id}`。

策略热更新（运行中的 `serve` 进程）：先 `switchboard policy check` 自检，再调用
`POST /api/policy/reload`。坏 YAML / 引用不存在的设备点会返回 400，旧策略继续生效；
鉴权与其它 `/api/*` 一致（配置了 token 时需 Bearer）。

`audit --file` 直接读历史 JSONL，不装配运行时、不需要设备在线；不给 `--file` 时默认读
`runtime.yaml` 里 `audit.path` 指向的审计文件（文件不存在才退回当前进程内存）；`--tail N`
取最后 N 条（`0` 为不限制），`--since` 不带时区按 UTC，`--json` 输出数组，`--export`
另存为 JSONL。轮转出的 `audit-*.jsonl` 会与活动文件一起被默认查询合并读取
（按时间戳排序），也可用 `--file` 单独查询。

`read` 在读数 `quality != good` 时退出码为 1；`--no-verify` 的写入回执是 `unverified`
（不是 `applied`），退出码为 1——跳过回读就没有"写入成功"的证据。

确认 token 默认由进程内随机密钥签发，跨进程重放会失败。需要「一个进程产生待确认、
另一个进程带 token 执行」时，先设置同一个密钥（至少 32 字节；弱密钥会拒绝启动）：

```powershell
$env:SWITCHBOARD_CONFIRM_SECRET = "现场约定的至少-32-字节长随机串"
```

急停会置上**停机闩锁**：Web 服务进程内在 `/api/resume`（页面上的「复位」按钮）之前
拒绝普通写入与旧确认 token；CLI 的 `stop` 是独立进程，进程退出后闩锁随之消失，
联锁写入连续性由现场流程保证。

一条命令跑完全部检查（pytest → ruff → mypy → selftest）：

```powershell
.venv/Scripts/python scripts/check.py --full
```

可选：把同一套检查挂到 `git push` 之前（一次性，仓库级）：

```powershell
git config core.hooksPath .githooks
```

钩子文件在 `.githooks/pre-push`；失败会阻止推送，`git push --no-verify` 可临时跳过。

### Web 前端开发

日常运行使用 wheel 内已经构建好的页面，不需要 Node.js。只有修改 `frontend/` 源码、
重新构建前端时才需要 Node.js 与 npm：

```powershell
cd frontend
npm ci
npm run test
npm run build   # vue-tsc 类型检查 + Vite 构建到 src/switchboard/web/
```

构建产物随 Python 包分发。重新打 wheel 前先删除 `build/`：setuptools 会保留上一次
`build/lib` 里的 `web/assets`，不清掉会把旧哈希文件一起打进包。前端开发服务器可用
`npm run dev`，默认监听 `http://127.0.0.1:5173/`，并把 `/api` 代理到
`http://127.0.0.1:8080/`；使用前先在 8080 端口启动 `switchboard serve`。重构计划见
[`docs/frontend-vue-refactor-plan.md`](docs/frontend-vue-refactor-plan.md)，
右侧实时分析栏的数据口径见
[`docs/frontend-analytics-panel.md`](docs/frontend-analytics-panel.md)；对话与用电流水
的落盘布局、接续规则和接口见 [`docs/history-persistence.md`](docs/history-persistence.md)。
字体、字号、颜色令牌、
间距与组件尺寸见 [`docs/frontend-ui-spec.md`](docs/frontend-ui-spec.md)。

### 模型设置界面

顶栏「设置」可以改每个厂商的 `kind`、`base_url`、`model`、密钥、`max_tokens` /
`temperature` / `timeout_s`，以及兼容开关：`supports_tools`、`supports_tool_choice`、
`strict_tools`、`system_role`（`user` 表示 system 提示退化成 user 前缀）、
`max_tokens_field`（部分网关只认 `max_completion_tokens`）、附加请求头。
「测试连接」会先发一次最小请求并附带一个空工具，用来确认端点真的接受 `tools`；
返回里给出耗时、回复与是否发送了 tools，失败也是 200 + `ok:false` 而不是接口报错。

- **API Key 存系统凭据库**：Windows 凭据管理器 / macOS 钥匙串 / Linux SecretService，
  条目为 service=`switchboard`、account=`llm:<provider>`。`switchboard models` 会显示来源。
- 其它改动写进 `config/llm.local.yaml`，**只记录与 `llm.yaml` 不同的字段**；基线文件不被改写，
  pyyaml 也就不会重排或丢掉里面的注释。该文件已 gitignore。
- 取值顺序：`api_key_env` 指向的环境变量 → 系统凭据库 → 本地文件（仅降级时）。
  界面只显示「已设置/未设置 + 来源」，任何接口都不回显明文。
- 升级路径：没装 `keyring` 时 key 只能存 `llm.local.yaml` 明文（界面标「本地文件（明文）」）；
  之后装上 keyring 重启，启动时会把明文迁进凭据库并从文件里删掉。删除 provider 会一并删掉凭据。
- `llm.yaml` 里定义的 provider 不能从界面删除（删了重启又复活），要下线请改基线文件；
  界面新增的 provider 可以删除，删到覆盖层为空时 `llm.local.yaml` 会自动消失。

接真实硬件时，把 `config/devices/*.yaml` 里的 `transport` 段改成实际地址即可，
Skill 层与 Agent 层完全不用动。

离线演练（真实 Modbus TCP，不接硬件）：

```powershell
# 起模拟器，并把指向它的临时配置写到 .tmp/field-sim
python scripts/sim_device.py --config config --port 15020 --emit-config .tmp/field-sim

# 另一个终端：按现场流程核对 / 写入 / 急停
switchboard --config .tmp/field-sim read power_distribution_room power_monitor_power_total --raw
python scripts/hardware_check.py --config .tmp/field-sim --expect power_distribution_room.power_monitor_power_total=1267.25 --write fresh_air_plant.air_valve_1_setpoint=50 --estop

# 一条命令跑完整演练并落证据
python scripts/field_rehearsal.py --config config --soak-duration 120
```

---

## 关键契约

### 设备档案（节选）

```yaml
id: fresh_air_plant
transport: { kind: modbus_tcp, host: 192.168.1.50, port: 502, unit_id: 1 }
points:
  air_valve_1_setpoint:
    kind: holding_register
    address: 8
    dtype: uint16
    label: 1#电动风阀开度设定
    writable: true
    unit: '%'
    min_value: 0
    max_value: 100
    min_interval: 1s           # 写入频率保护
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
    device_id="fresh_air_plant",
    point="air_valve_1_setpoint",
    value=50,
    actor="agent:session-7f2a",
    reason="用户要求把 1# 电动风阀开到 50%",
))
if receipt.status != "applied":
    ...  # denied / confirm_pending / failed / verify_mismatch
```

`receipt` 一定带 `decision`（命中了哪条规则）、`prev`/`final`（前后值）、`verified`（回读是否一致）。

---

## 当前边界

已经落地并且跑通的：核心模型、设备档案编解码与档案级字序
（`word_order: big|little`，只影响 int32/uint32/float32）、Mock / Modbus TCP / RTU 传输层、
策略引擎与四类规则、`CommandGateway`（回读校验、确认 token 单次使用且确认时按最新状态复核、
回读失败单列 `unverified` 终态、急停路径、非独占设备回读不一致降级为 `warning` 并写入审计）、
全部内置 Skill（含 `set_scene`、`query_history` / `update_history`）、
Agent 循环与工具分发、多厂商 LLM 适配
（OpenAI 兼容 + Anthropic，按 `config/llm.yaml` 切换）、后台状态刷新
（默认 poll 1s，可切 pull）、审计 JSONL 落盘（轮转、降级标记、`warning` 字段、
`audit --file` 历史查询）、
HTTP API + 极简 Web（对话、设备状态、急停、审计、确认弹窗、场景按钮、
定时任务面板：任务列表/批准/续期/重新批准/取消、执行记录与一键规划天气任务；
虚拟设备初值与故障注入、右侧可滚动栏：功率/用电/电压/电流折线、实时热力图与设备状态；
对话记录与用电/回路功率采样持久化到 SQLite（`history/history.db`，默认关闭，
`runtime.yaml` 的 `history.enabled` 打开），页面刷新或服务重启后自动接上，
并可在会话里查询/重命名/删除历史；输入框 `/sql` 可直接查改历史库）、
CLI 十个子命令（`read --raw` 打印原始字、地址、字序与 `read_at`；`set --dry-run`
只预演策略判定；`policy check` 离线校验策略引用）。
HTTP 另提供只读点表 `GET /api/devices`（address/dtype/scale/量程/字序/独占写）、
策略热更新 `POST /api/policy/reload`（成功/失败都写独立 JSONL 审计事件）与
影子状态 SSE 推送 `GET /api/events`（`hello` → `snapshot` → `state`，15s 心跳）。

`scripts/hardware_check.py` 提供现场验收入口：默认只读，`--expect-raw` / `--expect`
核对地址基准与工程值，`--write` 的写入一律经 `CommandGateway` 且强制写后回读，
`--estop` 可选，报告支持文本与 `--json`；尚未在真机运行。

`scripts/word_order_probe.py` 用于现场字序核对：只读一个 32 位点，按 big / little
分别解码，与已知工程值比对后给出建议；P1 执行清单见
[`docs/p1-checklist.md`](docs/p1-checklist.md)。

`scripts/soak.py` 用于稳定性浸泡：按指定 poll 周期运行，可选周期写入，
采样 Task 数、内存与审计文件轮转；P2 离线演练记录见
[`docs/field/p2-simulation.md`](docs/field/p2-simulation.md)。

`scripts/sim_device.py` + `scripts/field_rehearsal.py` 把同一套流程搬到**真实
Modbus TCP 从站**上：按档案映射点表、注入写不变/异常码，跑字序、写入回读、急停与
120s 浸泡。证据见 [`docs/field/evidence/tcp-rehearsal.json`](docs/field/evidence/tcp-rehearsal.json)；
这是离线演练，不改变 M6.3–M6.6 的未验收状态。

`scripts/sim_device.py` 把 `config/devices/*.yaml` 的点表跑成一台真实 Modbus TCP
从站（地址/dtype/scale/字序/初值都来自档案），可注入“写成功但值不变”和从站异常码。
`scripts/field_rehearsal.py` 用一条命令完成“起模拟器 → 写临时配置 → 字序核对 →
hardware_check 写入/回读/急停 → soak”，证据写到 `docs/field/evidence/tcp-rehearsal.*`。
这是离线演练，**不能**替代 M6.3–M6.6 的真机、8h 与物理急停验收。

`scripts/archive_release.py` 把配置、文档、证据与构建产物打成带 SHA256 manifest 的
zip；运维步骤见 [`docs/ops-runbook.md`](docs/ops-runbook.md)，交付评审见
[`docs/v1-delivery-review.md`](docs/v1-delivery-review.md)。

`switchboard selftest` 覆盖 9 个环节：初始读取、写后回读、越界拒绝、
跨设备缩放读数、互锁拦截、场景批量执行、急停、审计完整性与审计未降级——当前 9/9 通过，
且自检关闭调度器与使用历史，不写共享急停闩锁/定时任务库/历史库（可连续重复执行）。
`tests/` 1036 项（1035 passed / 1 skipped，跳过项为 Windows 无符号链接权限的归档用例；
2026-12-17 回归口径；前端 vitest 20 文件 / 138 项，含定时任务面板 `schedules.test.ts` 21 项），
其中 `tests/test_security.py` 68 项安全回归（鉴权、CSRF/Host、密钥不回显、路径遍历、
SQL 控制台护栏、字段与请求体上限、安全响应头），覆盖四类策略规则正/反例矩阵、字序与
mock seed 字序回归、非独占告警、`hardware_check.py` / `word_order_probe.py` / `soak.py` /
`archive_release.py` 的交付工具回归与问答库语料一致性 14 项；
测试用例清单见 [`docs/test-cases.md`](docs/test-cases.md)，
安全测试报告见 [`docs/security-testing.md`](docs/security-testing.md)。
`scripts/check.py --full` 一条命令跑完 pytest → ruff → mypy → qa 语料 → selftest → 前端。

Modbus TCP 已用进程内 pymodbus 从站做过回环验证：连接、写入、回读校验走通；
量程拒绝与变位频率拒绝由策略层测试覆盖（与传输层无关）。`tests/test_p1_simulation.py`
进一步用真实 TCP 客户端/服务端模拟了 P1 只读核对、安全点写入与急停、big/little 字序判定、
从站异常码、设备离线与多主站告警。RTU 的帧收发、同口多从站、读超时重连与写不重放
有传输层与运行时级测试覆盖（`tests/test_p1_rtu_simulation.py`），
但尚未在真实串口/RS-485 总线上联调。

模型侧已用真实厂商验证过一轮：2026-12-14 以 DeepSeek（`deepseek-chat`，OpenAI 兼容口）
跑通 CLI 与 HTTP 两条路径的两轮对话——写后回读、读数带 `quality`、水泵 `CF-pump`
二次确认与 token 单次性都按预期；设备传输层仍是 Mock。

**还没有实现**：

1. RTU 真实串口与 TCP 真实设备的现场联调（M6.3 / M6.4）
2. 8h 真机连续运行与现场多主站现象（`soak.py` 已提供加速演练；M6.5 / M6.6 现场部分）
3. 物理急停按钮与现场验收签字（CLI / HTTP 急停已测）

策略热更新已改为运行中可重载（`POST /api/policy/reload`），成功/失败都会写
`kind=event` 的 JSONL 审计记录；页面状态改为 SSE 推送（`GET /api/events`），
SSE 正常时保留 5s 状态对账，断线时自动回退到 1s 轮询。

