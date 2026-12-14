# 推进计划：M6 收尾与 v1 交付

> 制定日期：2026-12-08
> 依据：`README.md` 的「当前边界」、`docs/harness-plan.md` §2 基线与 M6 任务、当前工作区实测。
> 估算假设：1 名工程师 + 现场配合人员；单位为人日，不含硬件等待与返工。
> 与 `docs/harness-plan.md` 的关系：本文是 M6 及 v1 交付的**执行排期**；里程碑定义与不变量仍以
> `docs/harness-plan.md` 为准，两者冲突时先改那份文档再改这里。

---

## 1. 当前基线（2026-12-08 实测）

**一句话结论**：代码侧的 v1 功能已经完整，剩下的是真机、真模型、稳定性与交付动作。

| 维度 | 状态 | 证据 |
|---|---|---|
| 核心链路 | 完成 | Mock 全链路、设备档案编解码、策略四类规则、`CommandGateway` 回读与审计 |
| 传输层 | TCP/RTU 协议实现完成 | TCP 真实协议模拟 6 项、RTU 运行时模拟 3 项通过；两者均**未上真实硬件** |
| 字序 | 档案级 `word_order: big\|little` | `tests/test_word_order.py` 7 项、`word_order_probe.py` 6 项；**真机字序未核对** |
| 多主站 | 最小方案完成 | `exclusive_write: false` 时回读不一致为 `verify_mismatch` + `warning`，审计与 CLI 可见；TCP 模拟已覆盖，不做仲裁 |
| 现场工具 | `scripts/hardware_check.py` 等完成 | `hardware_check.py` 5 项、`word_order_probe.py` 6 项、`soak.py` 3 项（P2 演练）、`archive_release.py` 1 项；**未在真机运行** |
| selftest | 8/8 | 含「场景批量执行」环节 |
| 测试 | 200 项全绿 | `scripts/check.py --full`：pytest 200、ruff、mypy 41 文件、selftest 8/8 |
| 真模型 | 未冒烟 | 目前只有 Echo 与假网关验证协议；无厂商 key |
| 审计 | 内存 + JSONL 落盘完成 | 轮转、降级、`warning` 已测；`audit --file/--tail/--since/--json/--export` 可查历史文件 |
| 工作区 | 离线改动已提交 | 基线 tag `v0.9.0-m6-offline`；P0.2–P3 提交见 §11；现场项未关闭 |

**当前质量门**

```powershell
.venv/Scripts/python scripts/check.py --full
# pytest 200 passed / ruff 通过 / mypy 41 文件 0 错误 / selftest 8/8
```

---

## 2. v1 完成定义

全部满足才算 v1 交付（与 `docs/harness-plan.md` §1.2 一致，按当前进度收敛）：

- [ ] 真模型完成「关走廊灯 → 读电表总功率」两轮工具调用，模型全程看不到寄存器地址。
- [ ] Modbus TCP 真设备完成：只读核对、安全点写入、回读、审计、急停。
- [ ] Modbus RTU 真串口完成：单从站、多从站（同口不同 `unit_id`）、断线重连。
- [ ] 现场 `word_order` 用已知寄存器核对通过；地址基准与手册一致。
- [ ] 8h 连续运行（含 poller）无内存/Task 泄漏，审计轮转正常。
- [ ] 多主站场景按最小方案记录：回读不一致只出 `warning`，不误判设备故障。
- [ ] 审计可导出，抽查 10 条与操作日志对得上；落盘失败时回执 `audit_ok=False`。
      （离线：导出/抽查/降级已测；现场 10 条未对）
- [ ] 急停：物理按钮、CLI `stop`、HTTP `/api/estop` 三条路径均验证。
      （离线：CLI/HTTP 已测；物理按钮未验证）
- [x] `scripts/check.py --full` 全绿；README/规格/计划与代码一致。（200 passed）
- [ ] 一份现场验收记录（设备型号、地址、参数、结果、异常）归档。
      （模板与归档脚本就绪；记录未填）

**不在 v1 范围**：账号体系、策略热更新、多主站仲裁、OPC UA/MQTT、跨设备事务回滚、高可用。

---

## 3. 推进策略

按风险从低到高，每一步都有可复现证据，失败可以停在上一步：

1. **先离线、后现场**：能在 mock 上验证的，不带到现场。
2. **先只读、后写入**：现场第一天不写任何点；地址与原始字核对通过后才允许写安全点。
3. **先 TCP、后 RTU**：TCP 没有串口时序/接线变量，先排除协议与档案问题。
4. **先单机、后多主站**：多主站只在单机链路稳定后验证。
5. **写入口不变**：现场脚本也只走 `CommandGateway`，不做临时旁路。

---

## 4. 阶段与任务

### P0 · 现场前准备（无硬件，3–4 人日）

| ID | 任务 | 交付物 / 验收 | 依赖 | 预估 |
|---|---|---|---|---|
| P0.0 | 基线入库 | 评审当前 M6 离线改动后提交；打 tag `v0.9.0-m6-offline`；工作区干净 | 质量门全绿 | 0.5 |
| P0.1 | 真模型冒烟（M4.6） | `switchboard chat --provider <厂商>` 完成「关走廊灯 → 读电表总功率」两轮；记录日期、provider/model、工具调用序列、回读结果 | 厂商 key | 0.5 |
| P0.2 | 审计文件查询（M2.5 遗留） | `switchboard audit --file PATH --tail N --since ISO --json` 可查历史 JSONL；补测试与文档 | 无 | 0.5–1 |
| P0.3 | 现场接入包 | 目标设备的 TCP/RTU 档案模板、信号表、策略与场景清单、地址核对表；`hardware_check --json` 在 mock 上演练一次 | P0.0 | 0.5 |
| P0.4 | 故障演练（mock） | 覆盖设备离线、从站异常码、写成功但值不变、审计目录不可写、二次确认重放；记录回执与审计字段 | P0.0 | 0.5 |
| P0.5 | CI / 预提交门（建议） | 仓库托管允许时加 CI 跑 `check.py --full`；否则加本地 pre-push hook | P0.0 | 0.5 |
| P0.6 | 验收记录与 runbook 骨架 | 记录模板（设备/地址/参数/原始字/回执/审计/异常）与现场操作手册初稿 | P0.3 | 0.5 |

**P0 退出标准**：真模型冒烟有记录；审计历史可查；接入包与演练记录齐全；tag 已打。

### P1 · 真机接入（硬件到位后，3–4 人日）

> 现场执行步骤、故障排查与验收记录模板见 `docs/p1-runbook.md`。

| ID | 任务 | 交付物 / 验收 | 依赖 | 预估 |
|---|---|---|---|---|
| P1.1 | TCP 真设备只读核对 | 全部点 `read --raw`；`hardware_check --expect-raw/--expect` 通过；记录 `unit_id`、地址、dtype、原始字 | 硬件 + P0.3 | 1.0 |
| P1.2 | TCP 安全点写入与急停 | 选一个安全回路（建议备用回路）写入 → 回读 `verified=True` → 审计可查；急停在允许时验证 | P1.1 | 0.5 |
| P1.3 | RTU 单从站 | 串口参数（波特率/校验/停止位/超时）记录；只读核对，再写安全点 | 硬件 + P1.1 | 1.0 |
| P1.4 | RTU 多从站与断线重连 | 同口不同 `unit_id`；拔插/断线后恢复；读重试只重试读，写不重放 | P1.3 | 0.5–1 |
| P1.5 | `word_order` 现场核对（M6.1） | 用已知寄存器确认 big/little；必要时改档案并复测；记录原始字与工程值 | P1.1 | 0.5 |
| P1.6 | 多主站最小方案验证（M6.6） | 标记 `exclusive_write: false`；模拟 PLC 改写；确认只出 `warning`、审计带 `warning`、不误判故障 | P1.2 | 0.5 |

**P1 退出标准**：TCP 与 RTU 各有一次完整的「只读核对 → 写入 → 回读 → 审计」记录；RTU 多从站与断线重连有记录；字序与地址基准确认。

### P2 · 稳定性与验收（2 人日 + 等待）

| ID | 任务 | 交付物 / 验收 | 依赖 | 预估 |
|---|---|---|---|---|
| P2.1 | 8h 连续运行（M6.5） | poll 1s 下连续读写；记录内存、Task 数、审计文件大小与轮转；无未回收 Task | P1 全部 | 1.0 |
| P2.2 | 现场故障注入 | 设备离线、从站异常、回读不一致、审计不可写；确认回执与告警语义 | P2.1 | 0.5 |
| P2.3 | 审计抽查与导出 | 抽 10 条与操作日志对得上；导出文件可读；降级有标记 | P2.1 | 0.5 |
| P2.4 | 三条急停路径 | 物理按钮、`switchboard stop`、`POST /api/estop`；均不断模型、不排队 | P1 全部 | 0.5 |

**P2 退出标准**：8h 记录完整；故障注入结果符合预期；验收记录签字。

### P3 · 交付与后续（1–2 人日）

| ID | 任务 | 交付物 / 验收 | 依赖 | 预估 |
|---|---|---|---|---|
| P3.1 | 打包与安装 | wheel/sdist 可安装；`switchboard --help`、`selftest` 在干净环境通过 | P2 | 0.5 |
| P3.2 | 运维手册 | 启动/停止、轮转、token、常见故障、回滚步骤 | P2 | 0.5 |
| P3.3 | 交付评审 | 对照 §2 完成定义逐条签字；遗留项进 v2 backlog | P2 | 0.5 |
| P3.4 | 归档 | 验收记录、配置、审计样例、版本 tag 归档 | P3.3 | 0.5 |

---

## 5. 现场窗口建议顺序

```text
Day 1  只读：连接、读全部点、--expect-raw 核对地址与字序；不写
Day 2  安全点写入 + 回读 + 审计；TCP / RTU 各一次；急停（允许时）
Day 3  RTU 多从站、断线重连；多主站告警验证
Day 4  8h 稳定性启动（可跨夜）；故障注入与审计抽查
Day 5  验收记录、遗留项、回滚与运维交接
```

硬规则：**没有通过 `--expect-raw` 核对地址与字序之前，不进行任何现场写入。**

---

## 6. 质量门与证据留存

每个任务完成时至少跑：

```powershell
.venv/Scripts/python scripts/check.py --full
```

现场任务额外留存：

- `hardware_check.py --json` 报告（读点、原始字、期望值、写入回执、急停回执）。
- `switchboard read DEVICE POINT --raw` 输出（地址、字序、`read_at`）。
- 审计 JSONL 片段（至少包含一次 applied、一次 rejected、一次 verify_mismatch）。
- 设备型号、串口/TCP 参数、`unit_id`、接线与地址表。

证据缺失的任务不得标记完成——与 `docs/harness-plan.md` 的维护规则一致。

---

## 7. 风险登记

| 风险 | 影响 | 缓解 | 归属 |
|---|---|---|---|
| 硬件到位延迟 | M6.3–M6.5 卡住 | 先做 P0/P3；现场项保持未关闭状态，不用 mock 结果替代验收 | 计划层 |
| 地址基准或字序错误 | 读数差数量级、写入错点 | 只读核对先行；`--expect-raw` 对齐手册；不靠猜 40001 偏移 | P1.1/P1.5 |
| RTU 时序/校验问题 | 偶发超时、帧错误 | 记录波特率/校验/超时；只重试读，写不重放；必要时降低 poll 频率 | P1.3/P1.4 |
| 多主站并发写 | 回读误报故障 | `exclusive_write: false` + `warning`；不做仲裁；现场记录现象 | P1.6 |
| 真模型工具调用不稳定 | 冒烟失败或反复重试 | 厂商能力开关（`supports_tools` / `strict_tools`）；失败作为 `is_error` 回灌；不自动重试 | P0.1 |
| 审计落盘失败 | 事故无法追溯 | 回执 `audit_ok=False` + `degraded` 告警；交付前确认磁盘与目录权限 | P0.4/P2.2 |
| 现场写入误操作 | 影响生产回路 | 只用备用回路；写入前确认；急停路径独立验证 | P1.2 |
| 范围蔓延 | v1 延期 | 热更新、仲裁、账号、其他协议全部进 v2 backlog | 全程 |

---

## 8. 需要拍板的决定

1. **目标硬件清单与接入窗口**：设备型号、TCP/RTU、`unit_id`、可用测试回路、现场配合人。
2. **真模型 provider 与 key**：优先 DeepSeek / 通义 / OpenAI 中的哪一个；是否限制调用预算。
3. **v1 是否包含审计文件查询 CLI 与 CI**：建议包含 P0.2；CI 视仓库托管条件。
4. **允许现场写入的安全点**：建议备用回路（如 `relay_8`），需现场确认。
5. **验收负责人**：谁对照 §2 逐条签字，异常由谁判定。

---

## 9. v2 backlog（明确不在本次）

- 策略热更新（SIGHUP / 文件监听）。
- ~~`ShadowState` 变更监听器与 WebSocket 推送（D9）~~：变更监听器与 SSE 已于
  第三版 C9 实现；WebSocket 仍未做。
- 多主站仲裁或写入权协商。
- OPC UA / MQTT / KNX 传输层。
- 账号体系、多租户、远程暴露加固。
- 跨设备事务回滚与场景 strict 模式。

---

## 10. 本周立即行动（Top 3）

> 2026-12-08：以下三项已完成离线部分（P0.0、P0.2、P0.3、P0.4），P0.1 因无厂商 key 阻塞；
> P1/P2/P3 的离线准备也已推进。执行记录见 §11。

1. **P0.0**：评审并提交当前 M6 离线改动，打 `v0.9.0-m6-offline`，让后续现场改动有干净基线。
2. **P0.1 或 P0.2**：有厂商 key 就先做真模型冒烟；没有就先做审计文件查询 CLI（纯离线，可测）。
3. **P0.3 + P0.4**：准备现场接入包，并在 mock 上跑一遍故障演练与 `hardware_check --json`，把现场第一天压缩成只读核对。

---

## 11. 执行记录（2026-12-08）

| ID | 状态 | 证据 |
|---|---|---|
| P0.0 | 完成 | 提交 `6c1657a`，tag `v0.9.0-m6-offline`；`check.py --full` 全绿 |
| P0.1 | **阻塞** | 环境未设置任何厂商 key（DEEPSEEK / DASHSCOPE / OPENAI / MOONSHOT / ZHIPU / ANTHROPIC 均未设置），未执行 |
| P0.2 | 完成 | 提交 `c0aa921`；`audit --file/--tail/--since/--json/--export`；`tests/test_audit_cli.py` 14 项 |
| P0.3 | 完成 | [`docs/field/`](field/) 接入包；mock 演练报告见 `docs/field/evidence/` |
| P0.4 | 完成 | `tests/test_fault_drills.py` 6 项；[`docs/field/fault-drills.md`](field/fault-drills.md) |
| P0.5 | 完成 | [`.githooks/pre-push`](../.githooks/pre-push)；启用命令见 README |
| P0.6 | 完成 | [`docs/acceptance-record-template.md`](acceptance-record-template.md)；`p1-runbook.md` §7 已链接 |

P0.1 解除条件：配置任一支持 tools 的 provider key（推荐 DeepSeek / 通义 / OpenAI），
然后按 P0.1 记录日期、provider/model、工具调用序列与回读结果。

### P1 离线准备（2026-12-08）

| 项目 | 状态 | 证据 |
|---|---|---|
| P1 执行清单 | 完成 | [`docs/p1-checklist.md`](p1-checklist.md)（P1.1–P1.6 逐项命令、通过标准、证据命名） |
| 字序核对工具 | 完成 | `scripts/word_order_probe.py`；`tests/test_word_order_probe.py` 6 项 |
| 流程 mock 演练 | 完成 | [`docs/field/p1-rehearsal-mock.md`](field/p1-rehearsal-mock.md)；`docs/field/evidence/` |
| 真实 TCP 协议模拟 | 完成 | `tests/test_p1_simulation.py` 6 项：只读核对、写入/急停/审计、big/little 字序、异常码、离线、多主站告警 |
| RTU 运行时模拟 | 完成 | `tests/test_p1_rtu_simulation.py` 3 项：同口多从站、读超时重连、写不重放 |
| P1.1–P1.6 现场任务 | **待硬件** | 现场证据缺失，不得标记完成 |

现场开始前需要提供：

1. 设备型号与传输方式（TCP `host:port` / RTU `COMx` + 串口参数）。
2. `unit_id` 与点表（手册编号、kind、dtype、scale、是否 32 位）。
3. 安全测试点与现场配合人。
4. 是否多主站（PLC 是否写同一批寄存器）。
5. 允许的现场窗口。

在硬件与参数到位前，P1.1–P1.6 保持未关闭；mock 演练结果不用于验收。

### P2 离线准备（2026-12-08）

| 项目 | 状态 | 证据 |
|---|---|---|
| 浸泡脚本 | 完成 | `scripts/soak.py`：poll + 可选周期写入，采样 Task/内存/审计 |
| 加速浸泡演练 | 完成 | 60s / poll 100ms / 60 次写入：无 Task 泄漏、审计轮转 2 文件 60 条；[`docs/field/evidence/soak-mock.json`](field/evidence/soak-mock.json) |
| 审计抽查与导出 | 完成 | 最后 10 条全部 applied、ID 唯一、时间戳单调；导出与当前文件一致 |
| 急停模拟 | 完成 | CLI `stop` 8/8；HTTP `/api/estop` 由 `tests/test_server.py` 覆盖 |
| P2.1–P2.4 现场任务 | **待现场** | 8h 真机、物理按钮、现场故障注入与审计抽查 |

模拟记录见 [`docs/field/p2-simulation.md`](field/p2-simulation.md)。模拟不能关闭 8h 真机、
物理急停按钮与现场磁盘/权限相关的任务。

### P1/P2 离线 TCP 演练（2026-12-14）

新增两个离线工具，把 P1/P2 的**命令路径**在真实 Modbus TCP 上跑一遍：

- `scripts/sim_device.py`：按 `config/devices/*.yaml` 起真实 pymodbus TCP 从站
  （地址/dtype/scale/字序/初值来自档案），可注入 `--fail-writes`（写成功但值不变）
  与 `--exception-code`（从站异常码）。
- `scripts/field_rehearsal.py`：起模拟器、写临时配置、跑 `word_order_probe` →
  `hardware_check --expect-raw/--write/--estop` → `soak`，证据落
  [`docs/field/evidence/tcp-rehearsal.json`](field/evidence/tcp-rehearsal.json)。

120s 演练结果：字序 `big` 与原始字 `0x404C 0xCCCD` 一致；写入 applied + 回读通过；
急停 9 个回路；soak 60 次 applied、无 Task 泄漏、审计 60 条无坏行。

这仍是离线演练：没有真实串口、总线干扰、PLC 并发与物理急停。P1.1–P1.6 与
P2.1–P2.4 的现场部分保持未关闭。

### P3 离线准备（2026-12-08）

| 项目 | 状态 | 证据 |
|---|---|---|
| P3.1 打包与安装 | 完成（离线） | wheel/sdist 构建；干净 venv 安装后 `--help`、`selftest` 8/8；[`docs/field/p3-packaging.md`](field/p3-packaging.md) |
| P3.2 运维手册 | 完成 | [`docs/ops-runbook.md`](ops-runbook.md)：安装、启停、审计、故障、回滚 |
| P3.3 交付评审 | 完成（离线部分） | [`docs/v1-delivery-review.md`](v1-delivery-review.md)；现场项未关闭 |
| P3.4 归档脚本 | 完成 | `scripts/archive_release.py`；`tests/test_p3_delivery.py` 1 项；`--no-dist` 演练 41 文件（含 `docs/completion-plan.md`） |
| 现场交付动作 | **待现场** | 真机安装、验收签字、最终归档与 v1.0.0 tag |

评审结论：离线部分可交付；真模型、真 TCP/RTU、8h、物理急停与验收记录仍未完成，
不得提前打 `v1.0.0`。
