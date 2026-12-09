# harness 完善计划

> 制定日期：2026-12-08
> 依据：三份只读审计（代码完成度、文档-代码一致性、质量门与测试覆盖）+ 合并
> `claude/suspicious-swirles-b8d17b` 后的实测基线。
> 维护规则：每项关闭时补「验证证据」；没有证据的项不得标记完成。
> 与 `docs/harness-plan.md` 的关系：里程碑定义与不变量仍以那份为准，本文是当前这一轮的
> **差距清单与执行排期**；两者冲突时先改 `harness-plan.md` 再改这里。
> 后续：本文 P1/P2 关闭后，第二轮差距与任务见
> [`docs/completion-plan-2.md`](completion-plan-2.md)。

---

## 0. 本轮动作与基线

- 把分支 `claude/suspicious-swirles-b8d17b` 的 12 个提交 fast-forward 合并进 `main`，
  `v0.9.0-m6-offline` 已进入主线历史；合并前逐文件核对过工作区未提交改动与该分支
  首个提交 `6c1657a` 完全一致（无内容丢失）。
- 合并后基线（2026-12-08 实测）：

```
.venv/Scripts/python -m pytest -q          175 passed
.venv/Scripts/python -m ruff check src tests scripts   All checks passed
.venv/Scripts/python -m mypy src/switchboard           no issues in 41 files
.venv/Scripts/switchboard.exe selftest                 8/8
```

- 分支带进来的 P0–P3 交付物（审计文件查询、故障演练、真实 TCP/RTU 模拟、pre-push、
  验收模板、浸泡与归档脚本）**不再重复实现**，本文只处理合并后仍然存在的差距。

---

## 1. 完成度判定

| 层 | 状态 | 证据 | 仍缺 |
|---|---|---|---|
| 核心链路 | 完成 | Mock 全链路、selftest 8/8 | — |
| `transport/` | 协议完成，现场未验收 | 真实 pymodbus TCP 模拟 6 项；假串口 RTU 3 项 | 真串口 / 真设备（M6.3/M6.4） |
| `devices/` | 完成 | 档案编解码、字序 7 项、地址核对工具 | 真机字序（M6.1 现场部分） |
| `state/` | 完成 | 影子状态、quality、poller 12 项 | 变更事件（D9 明确 v1 不做） |
| `policy/` | 四类规则完成 | 正/反例矩阵、短路、fail-closed | 急停被 `device_state` 全拒（P1.2） |
| `gateway.py` | 单点/批量/回读/审计完成 | 15 项 + 非独占告警 | 确认不复判（P1.1）、重复点（P1.3）、回读失败语义（P1.4） |
| `skills/` | 6 个 Skill 完成 | 场景 6 项、开关/抄表 | 部分 Skill 的 run 路径缺直接测试（P2.6） |
| `agent/` | 循环与多厂商完成 | 14 项（脚本化假模型） | CLI 确认回路、会话/LLM 生命周期（P2.4） |
| 审计 | 落盘/轮转/降级/查询完成 | `test_audit.py` 8 项 + `test_audit_cli.py` 14 项 | 降级不复位（P2.3） |
| HTTP/Web | 端点完成 | `test_server.py` 12 项 | `--host` 绕过鉴权（P1.5）、前端不带 token（P2.5） |
| CLI | 9 个子命令 + `audit --file` | `test_audit_cli.py`、`test_hardware_check.py` | `risk` 固定 LOW、跨进程 token（P2.1） |
| 交付工具 | 完成 | `hardware_check` / `word_order_probe` / `soak` / `archive_release` | 真机运行记录 |
| 文档 | 基本对齐 | 分支 `cb78d46` 已按代码校正一轮 | 急停语义、判定顺序、并发表述（P1.7） |

---

## 2. 差距清单（按影响排序）

### 高

1. **确认 token 不复判策略。** `gateway.confirm()` 校验 token 后直接构造
   `allow` 执行；签发后互锁条件变化（如总闸闭合），确认仍会写入。与
   `docs/policy-spec.md`「再次判定 → allow」不符。
2. **`--host` 绕过鉴权。** `create_app()` 用 `runtime.settings.server.bind` 判断是否
   回环，而 uvicorn 用 `--host`；`--host 0.0.0.0` + 配置仍为 `127.0.0.1` 时服务暴露
   在 0.0.0.0 却完全不鉴权。
3. **急停被设备状态拒绝。** `emergency_stop()` 仍走 `device_state` 判定；总线读失败
   使影子状态为 `error` 时，全部回路 `rejected`，根本不尝试下发。

### 中

4. **批量重复点绕过 `min_interval`。** 同一批次里同一 `(device, point)` 出现两次，
   两条都按写前快照放行。
5. **回读失败仍算成功。** 回读抛 `TransportError` 时 `verified=None` 但状态仍为
   `applied`、`receipt.ok=True`、CLI 退出 0。
6. **CLI `set` 固定 `risk=LOW`**，且确认密钥是进程内随机值：`set --confirm` 在新进程
   必然失败，`_print_receipt` 打印的重跑命令是死路径。
7. **审计降级不可复位。** `_degraded` 一旦置位永久拒绝写盘。
8. **`scripts/check.py` 参数透传错误。** `-k audit` 只把 `-k` 传给 pytest。
9. **`switchboard stop` 忽略 `audit_ok`**，审计降级时仍退出 0，与
   `harness-plan.md` §0 决定 6 不符。

### 低

10. 急停只断开关位点，模拟量输出保持原值（语义待决定）。
11. LLM 会话字典只增不减，适配器 `aclose()` 无调用点。
12. poller 对持续失败的设备没有退避。
13. `types-PyYAML` 未进 `dev` extra，干净环境 mypy 可能失败。
14. 若干死代码 / 未接线能力（`ShadowState.forget`、`AuditLog.since` 等）。

---

## 3. 本轮（P1）落地项

| ID | 任务 | 改动 | 验收 |
|---|---|---|---|
| P1.1 | 确认时重新判定策略 | `gateway.confirm()` 用最新快照重跑 `PolicyEngine.evaluate`（风险按 LOW，避免再次要求确认）；`deny` 则返回 `rejected` 并带新规则 id；`allow/confirm` 继续执行，且 allow 决策保留原 `rule_id` | 新测试：签发 token → 总闸闭合 → `confirm` 返回 `rejected`/`IL-gate`；正常路径回执 `decision.rule_id` 非空 |
| P1.2 | 急停跳过设备状态 | `engine._evaluate` 的 emergency 短路移到 `device_state` 之前，保留静态与量程检查 | 新测试：影子状态 `quality=error` 时急停仍尝试下发；离线时返回 `failed` 而不是 `rejected` |
| P1.3 | 批量重复点拒绝 | `gateway.write_many` 对同批重复 `(device, point)` 的后续命令返回 `rejected`/`duplicate_point` | 新测试：同批 `r1=true, r1=false`，第二条被拒 |
| P1.4 | 回读失败语义 | 新增 `ReceiptStatus.UNVERIFIED`；回读抛错时状态为 `unverified`、`ok=False`；CLI/Web/摘要显示为「未校验」 | 新测试：回读抛 `TransportError` → `unverified` 且 `ok=False` |
| P1.5 | 鉴权按实际监听地址 | `create_app(..., bind=)`；lifespan 与中间件统一用有效 host；CLI `serve --host` 传入 | 新测试：`bind=0.0.0.0` 时无 token 401、带 token 200 |
| P1.6 | 工具链与退出码 | `check.py` 全量透传 pytest 参数；`switchboard stop` 计入 `audit_ok` | `python scripts/check.py -k audit` 只跑匹配用例；审计降级时 stop 非零退出 |
| P1.7 | 文档同步 | README 急停表述、`policy-spec.md` 急停/判定顺序、`architecture.md` 判定顺序与「并发执行」、本文件 | 文档与代码逐条对照 |

**P1 退出标准**：上述新测试全部通过；`scripts/check.py --full` 四步全绿；
`rg "device_state" src/switchboard/policy/engine.py` 的 emergency 分支顺序与文档一致。

**P1 验证证据（2026-12-08 实测）**

```
.venv/Scripts/python scripts/check.py --full
  pytest      183 passed
  ruff        All checks passed
  mypy        no issues in 41 source files
  selftest    8/8

.venv/Scripts/python scripts/check.py -k test_audit_cli
  pytest -q -k test_audit_cli   → 14 passed, 169 deselected
```

Web 冒烟（`serve --host 127.0.0.1`）：`/api/health` ok、`/api/state` 两台设备均 connected、
`POST /api/scenes/home` 3/3 applied，页面正常渲染。

新增用例：

| 用例 | 文件 |
|---|---|
| `test_confirm_rechecks_interlock_after_state_change` | `tests/test_gateway.py` |
| `test_confirm_keeps_rule_id_for_audit` | `tests/test_gateway.py` |
| `test_emergency_stop_attempts_write_when_state_is_error` | `tests/test_gateway.py` |
| `test_emergency_stop_offline_reports_failed_not_rejected` | `tests/test_gateway.py` |
| `test_batch_rejects_duplicate_point` | `tests/test_gateway.py` |
| `test_readback_failure_is_unverified` | `tests/test_gateway.py` |
| `test_host_override_uses_effective_bind_for_auth` | `tests/test_server.py` |
| `test_host_override_without_token_refuses_to_start` | `tests/test_server.py` |

P1 全部关闭；P2 未开始。

---

## 4. P2 收尾项（2026-12-08 已全部关闭）

| ID | 任务 | 落地方式 | 验证 |
|---|---|---|---|
| P2.1 | CLI 风险等级与持久化确认密钥 | `set --risk low\|medium\|high`；`SWITCHBOARD_CONFIRM_SECRET` 由 `build_runtime` 注入 `PolicyEngine`，未设置时回执提示 token 仅本进程有效；`hardware_check --write` 同样支持 `--risk` | `test_confirm_secret_is_shared_across_processes`、`test_confirm_tokens_do_not_cross_processes_without_secret`、`test_cli_set_exposes_risk_level` |
| P2.2 | 模拟量急停语义 | 急停覆盖全部可写输出；档案新增 `emergency_value`（必须在量程内）与 `emergency_stop`；默认开关 `false`、模拟量 `min_value`/0 | `test_emergency_stop_zeroes_writable_analog_outputs`、`test_emergency_value_override_and_opt_out`、`test_emergency_value_must_stay_in_range` |
| P2.3 | 审计降级复位 | writer 对写失败按 0.5s 起指数退避（上限 10s）重开文件并补写；恢复后清除 `degraded`；降级期间记录仍入队 | `test_jsonl_sink_recovers_after_disk_becomes_writable` |
| P2.4 | 会话与 LLM 生命周期 | `AgentSession.aclose()`；服务端切换 provider、淘汰旧会话（上限 32）与关闭时调用；CLI chat 退出时关闭 | `test_agent_session_aclose_closes_llm`、`test_sessions_are_capped` |
| P2.5 | Web 鉴权 | 页面新增 token 输入（存 localStorage），`api()` 自动带 `Authorization: Bearer` | `test_web_ui_can_send_bearer_token` + preview 冒烟 |
| P2.6 | Skill run 路径补测 | `read_meter`（正常/未知信号/降级）、`list_devices`、`emergency_stop` 直接用例 | `test_p2_fixes.py` 5 项 |
| P2.7 | poller 退避 | 按设备统计连续失败，达到阈值后指数退避（上限 60s）；整轮退避不重置失败计数 | `test_poller_backs_off_failing_device`、既有 `test_poller_survives_read_failures` |
| P2.8 | 依赖与锁 | `types-PyYAML` 进 `dev` extra，`uv lock` 重新生成（43 包） | 干净环境 `mypy` 不再依赖偶然安装的 stubs |
| P2.9 | 回读质量保持 | 写后不再无条件把影子状态改成 `GOOD`；回读带回的 `error` 质量原样保留 | `test_write_keeps_readback_quality` |

**P2 验证证据（2026-12-08 实测）**

```
.venv/Scripts/python -m pytest -q          200 passed
.venv/Scripts/python -m ruff check ...     All checks passed
.venv/Scripts/python -m mypy ...           no issues in 41 source files
.venv/Scripts/python scripts/check.py --full   pytest / ruff / mypy / selftest 全绿
```

CLI 冒烟（临时 config、审计关闭）：`set ... --risk high` → `待确认`；
设置 `SWITCHBOARD_CONFIRM_SECRET` 后，另一个进程用 `--confirm <token>` → `已执行`、回读通过。

行为变化（需要现场知晓）：

- `switchboard stop` 现在会同时把可写模拟量写到安全值（仓库示例里是 `dim_1=0`），
  因此回执数从 8 变为 9；`emergency_stop: false` 的点不受影响。
- 未设置 `SWITCHBOARD_CONFIRM_SECRET` 时，CLI 不再打印"重新执行 --confirm"，
  而是明确提示 token 只在本进程有效。

---

## 5. 不可离线完成（保持未关闭）

- M6.3 RTU 真实串口、M6.4 TCP 真设备、M6.5 8h 稳定性、M6.6 多主站现场现象。
- M4.6 真模型冒烟（需要厂商 key）。
- P0.1 真模型冒烟、P1/P2 现场验收记录。

这些项不得用 mock / 模拟结果替代验收，也不在本轮标记完成。

---

## 6. 不变量与质量门

任何改动都不得违背 `CLAUDE.md` 五条约束与 `harness-plan.md` §3 的 I1–I8。每项关闭前至少跑：

```powershell
.venv/Scripts/python scripts/check.py --full
```

新增写路径必须保留 `verify_readback=True` 语义；急停不得引入 LLM、确认或排队。
