# v1 交付评审（离线部分）

- 日期：2026-12-08（P1/P2 收口后复核）
- 分支：`main`（基线 tag `v0.9.0-m6-offline` 已合入）
- 质量门：`scripts/check.py --full` → pytest 200 passed / ruff 通过 / mypy 41 文件 0 错误 / selftest 8/8
- 结论：**代码、工具与模拟证据已就绪；现场验收未完成，不能宣布 v1 交付。**

## 1. 对照 `docs/advance-plan.md` §2 完成定义

| # | 完成定义 | 状态 | 证据 / 缺口 |
|---|---|---|---|
| 1 | 真模型完成「关走廊灯 → 读电表总功率」两轮工具调用 | **完成（2026-12-14）** | DeepSeek `deepseek-chat`（OpenAI 兼容口）：CLI 与 HTTP 各两轮，写后回读、`quality`、水泵确认与 token 单次性均验证；传输层仍为 Mock |
| 2 | Modbus TCP 真设备：只读、安全点写入、回读、审计、急停 | **未完成** | 真实 pymodbus TCP 模拟 6 项通过；真机未接 |
| 3 | Modbus RTU 真串口：单从站、多从站、断线重连 | **未完成** | 传输层 + 运行时模拟 3 项通过；真实串口未接 |
| 4 | 现场 `word_order` 与地址基准核对 | **未完成** | `word_order_probe.py` + 模拟通过；现场已知寄存器未核对 |
| 5 | 8h 连续运行（含 poller）无泄漏、审计轮转正常 | **未完成** | 60s 加速浸泡无 Task 泄漏、轮转 2 文件 60 条；8h 未跑 |
| 6 | 多主站最小方案：回读不一致只出 `warning` | **未完成** | TCP 模拟多主站告警通过；现场 PLC 并发未验证 |
| 7 | 审计可导出，抽查 10 条对得上；落盘失败 `audit_ok=False` | **部分完成** | 导出/抽查/降级语义有测试；现场 10 条未对 |
| 8 | 急停：物理按钮、CLI、HTTP 三条路径 | **部分完成** | CLI 9/9（含模拟量归零）、HTTP 端点测试通过；物理按钮未验证 |
| 9 | `check.py --full` 全绿；README/规格/计划与代码一致 | **完成** | 200 passed；文档已同步 |
| 10 | 一份现场验收记录归档 | **部分完成** | 模板与归档脚本就绪；记录未填写 |

## 2. 离线交付物清单

| 交付物 | 位置 |
|---|---|
| 基线 tag | `v0.9.0-m6-offline` |
| 审计文件查询 | `switchboard audit --file/--tail/--since/--json/--export` |
| 现场接入包 | [`docs/field/`](field/) |
| 字序核对工具 | `scripts/word_order_probe.py` |
| 稳定性浸泡 | `scripts/soak.py` |
| 交付归档 | `scripts/archive_release.py` |
| P1 执行清单 | [`docs/p1-checklist.md`](p1-checklist.md) |
| P1/P2 模拟记录 | [`field/p1-rehearsal-mock.md`](field/p1-rehearsal-mock.md)、[`field/p2-simulation.md`](field/p2-simulation.md) |
| 打包与安装记录 | [`field/p3-packaging.md`](field/p3-packaging.md) |
| 运维手册 | [`docs/ops-runbook.md`](ops-runbook.md) |
| 验收记录模板 | [`docs/acceptance-record-template.md`](acceptance-record-template.md) |
| 完善计划与 P2 收尾证据 | [`docs/completion-plan.md`](completion-plan.md)、[`docs/completion-plan-2.md`](completion-plan-2.md) |
| 第三版离线收口 | [`docs/completion-plan-3.md`](completion-plan-3.md)：策略热更新、写前预演、只读点表、确认复核收紧、`policy check` |
| 审计事件与实时推送 | 策略重载写 `kind=event` JSONL；`GET /api/events` SSE + 前端断线回退轮询 |
| 离线 TCP 现场演练 | `scripts/sim_device.py` + `scripts/field_rehearsal.py`；[`docs/field/evidence/tcp-rehearsal.json`](field/evidence/tcp-rehearsal.json)（120s/60 写/无泄漏），不替代真机验收 |

## 3. 阻塞项（现场交付前必须解决）

1. ~~**厂商 key**~~：已完成（DeepSeek，2026-12-14）。
2. **硬件与参数**：设备型号、TCP/RTU、`unit_id`、点表、安全测试点、现场配合人。
3. **现场窗口**：按 [`p1-checklist.md`](p1-checklist.md) 执行 P1.1–P1.6。
4. **8h 窗口与物理急停**：P2.1/P2.4 现场部分。
5. **验收负责人**：对照 §1 逐条签字，异常由谁判定。

## 4. 建议的发布步骤

1. 完成 P1/P2 现场证据，填写 `acceptance-record-template.md`。
2. `scripts/check.py --full` 全绿，`hardware_check --json` 报告归档。
3. 按 `docs/advance-plan.md` §2 逐条签字。
4. 打 `v1.0.0` tag（**现场验收完成后**，不要提前打）。
5. `python scripts/archive_release.py --include-audit` 归档交付包。

## 5. v2 backlog（明确不在 v1）

- 策略热更新（SIGHUP / 文件监听）。
- `ShadowState` 变更监听器与 WebSocket 推送。
- 多主站仲裁或写入权协商。
- OPC UA / MQTT / KNX 传输层。
- 账号体系、多租户、远程暴露加固。
- 跨设备事务回滚与场景 strict 模式。

## 6. 评审结论

P1/P2 收口后重新复核：写入语义（确认复核、unverified、重复点）、急停安全值、
鉴权与运维项（审计恢复、会话释放、poller 退避、token 配置）均已进入主线；
第三版又补了策略热更新、写前预演、只读点表、确认复核收紧与 `policy check`；
wheel/sdist 在干净 venv 重新安装并通过 `selftest` 8/8；归档演练 41 文件。
离线部分已经达到可交付状态；现场部分（真模型、真 TCP/RTU、8h、物理急停、
验收记录）仍有明确缺口。在缺口关闭前，版本保持 `0.1.0` / tag
`v0.9.0-m6-offline`，不宣称 v1 交付完成。
