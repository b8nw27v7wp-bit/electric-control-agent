# harness 完善计划（第二版）

> 制定日期：2026-12-09
> 基线：`main` @ `3b8a6b0`（`bc0ed2c` P1/P2 收口，`3b8a6b0` P3 交付物复核）
> 上一版：[`docs/completion-plan.md`](completion-plan.md) —— P1（写入语义）、P2（九项运维）已全部关闭
> 维护规则：每项关闭时补实际命令输出；没有证据的项不得标记完成。
> 与 `docs/harness-plan.md` 冲突时，先改那份再改这里。

---

## 0. 第二轮要解决什么

第一版解决的是**动作对不对**：确认 token 复核、回读失败语义、急停边界、鉴权地址、
审计恢复。第二轮解决的是**说得清、测得全、交付得住**：

1. **语义一致性**：跳过回读、审计字段、HTTP 错误码这些边界不能各说各话。
2. **文档与代码一致**：上一轮只对齐了部分表格，仍有旧默认值和“已实测”表述。
3. **测试空白**：token 过期、`/api/confirm` 成功路径、`read --raw`、离线工具分发。
4. **交付工具**：`--device` 与 `--estop` 的语义冲突、只读点表、质量门前置。

本轮全部可离线完成；现场项与 v2 功能单列，不在本轮范围。

---

## 1. 第一版关闭确认

| 范围 | 状态 | 证据 |
|---|---|---|
| P1.1–P1.7 写入语义与工具链 | 关闭 | `bc0ed2c`；`tests/test_gateway.py`、`tests/test_server.py`、`tests/test_p2_fixes.py` |
| P2.1–P2.9 运维收尾 | 关闭 | 同上；`docs/completion-plan.md` §4 |
| P3 离线交付（打包/手册/评审/归档） | 关闭 | `3b8a6b0`；`docs/field/p3-packaging.md` 复跑记录 |
| 质量门 | 200 passed / ruff / mypy 41 文件 / selftest 8/8 | `scripts/check.py --full` |
| 工作区 | 干净（仅未跟踪 `.claude/`） | `git status --porcelain` |

---

## 2. 第二轮差距（按证据）

| ID | 差距 | 证据 | 类别 | 影响 |
|---|---|---|---|---|
| R1 | `verify_readback=False` 时回执仍是 `applied`，与 `unverified` 语义冲突 | `gateway.py:365-413`（`已跳过回读校验` 分支直接落到 `APPLIED`） | 语义 | 中 |
| R2 | `selftest` 的“审计记录完整”只数内存条数，审计落盘降级也能通过 | `cli.py:457` | 可观测 | 中 |
| R3 | `hardware_check --device X --estop` 仍会断开**全部**设备 | `hardware_check.py:209-212`（`emergency_stop()` 未传 `device_id`） | 现场工具 | 高 |
| R4 | 审计只存 `command.reason`，不存 `decision.reason`；拒绝/确认原因只能靠 rule_id 猜 | `policy/audit.py` 的 `AuditRecord`、`AuditLog.record()` | 可观测 | 中 |
| R5 | 模型/会话构造失败返回 500，而不是 400/502 | `server.py:216-228`（`build_llm` 在 `try` 之外）、`server.py:372` | HTTP 契约 | 中 |
| R6 | 计划中的“只读型号/点表”没有入口：`/api/state` 不含 address/dtype/scale/word_order | `server.py:331-347`；`harness-plan.md` §0 决定 4 | 功能缺口 | 中 |
| R7 | 文档残留旧结论：默认 `pull/2s`、审计 `1s 定时 flush`、“实测 OpenAI/DeepSeek/通义”、token “确认成功后作废” | `harness-plan.md:23,398,416,420`；`policy-spec.md:163-169`；`architecture.md:146` | 文档一致性 | 中 |
| R8 | 测试空白：token 过期、`/api/confirm` 成功路径、`read --raw`、`chat --offline` 的工具分发 | `engine.py:419`（过期分支无测试）、`test_server.py` 仅 404 用例、`cli.py:71` 无测试、`EchoLLM` 不产生 tool_calls | 测试 | 中 |
| R9 | 死代码/未接线能力：`watch_points()` 只被测试调用；`Device.probe()` 无调用；`ShadowState.forget()`、`AuditLog.since()` 无生产调用 | `engine.py:244`、`config.py:289-300`、`device.py:82`、`shadow.py:83`、`audit.py:409` | 维护性 | 低 |
| R10 | 质量门前置未启用：`core.hooksPath` 未设置、无 CI、`ruff format` 未纳入 | `git config --get core.hooksPath` 空；无 `.github/` | 交付 | 低 |

---

## 3. 任务与验收

### R1 · 跳过回读必须显式 `unverified`

- **现状**：`verify_readback=False` 时 `final=请求值`、`verified=None`、状态 `APPLIED`，
  只在 `detail` 里写“已跳过回读校验”。这等于把“没有证据”当成“成功”，
  与 P1.4 刚建立的 `unverified` 语义自相矛盾。
- **改动**：该分支状态改为 `ReceiptStatus.UNVERIFIED`，`detail` 保留原因；
  `receipt.ok` 自然为 False。CLI 已能显示“回读未校验”，无需再改。
- **验收**：新增用例“`verify_readback=False` → `unverified` 且 `ok=False`”；
  `switchboard set --no-verify` 的退出码为 1。
- **预估**：0.3 人日。

### R2 · selftest 覆盖审计降级

- **现状**：`selftest` 第 8 项只检查 `len(rt.audit) >= 9`。审计目录不可写时，
  内存记录仍然存在，这一项照样通过，与 `harness-plan.md` §0 决定 6
  （“审计失败要能被看见”）不一致。
- **改动**：增加 `rt.audit.degraded is False`（或把降级原因带进检查 detail）；
  降级时该项 FAIL、退出码非零。运行环境故意不可写时，允许通过环境变量跳过？
  不做跳过开关，保持 fail-closed。
- **验收**：临时把 `audit.path` 指到目录，`selftest` 返回非零；
  正常配置仍 8/8。
- **预估**：0.2 人日。

### R3 · `hardware_check --estop` 尊重 `--device`

- **现状**：`--device` 只过滤读点与期望值；`--estop` 调 `emergency_stop()` 不传
  `device_id`，会把所有设备断开。现场用 `--device sim --estop` 演练时可能误断别的设备。
- **改动**：`emergency_stop(device_id=...)`；`--device` 为空时保持全局急停。
  在报告里写明急停范围。文档补一句“`--estop` 默认跟随 `--device`”。
- **验收**：新增子进程用例：`--device sim --estop` 只产生该设备的回执；
  不传 `--device` 仍返回全部回路。
- **预估**：0.3 人日。

### R4 · 审计记录补齐决策原因

- **现状**：`AuditRecord.reason` 存的是 `command.reason`（“谁为什么发起”）；
  `decision.reason`（“哪条规则、为什么拒绝/要求确认”）没有落盘。
  事后追责只能看到 `rule_id`，看不到规则当时给出的解释。
- **改动**：`AuditRecord` 增加 `decision_reason: str = ""`；`AuditLog.record()`
  从 `receipt.decision` 填入；JSONL 字段向后兼容（旧文件缺字段按空串读）。
  CLI/Web 的审计行显示该字段（有值时）。
- **验收**：拒绝、确认、放行三类记录各断一次 `decision_reason`；
  `audit --file` 读取旧文件不报错。
- **预估**：0.5 人日。

### R5 · HTTP 错误码收口

- **现状**：`build_llm()`、`llm_config.provider()` 在 `/api/chat` 的 `try` 之外；
  provider 名非法、缺 key、缺包都会变成 500，界面只能显示“服务器错误”。
- **改动**：`session_for()` 内捕获 `SettingsError` / `LLMError` / `RuntimeError`，
  映射为 400（配置/参数错）或 502（上游模型不可用）；错误体包含 provider 名。
- **验收**：新增 ASGI 用例：未知 provider → 400；provider 合法但缺 key → 502；
  现有 echo 用例仍 200。
- **预估**：0.5 人日。

### R6 · 只读点表入口

- **现状**：`harness-plan.md` §0 决定 4 写的是“只读型号/点表 + 虚拟设备初值与故障注入”，
  目前只有后半部分；`/api/state` 只返回 name/label/kind/writable/unit/value/quality。
- **改动**：新增 `GET /api/devices`，返回设备型号、传输层、`word_order`、
  `exclusive_write` 与每个点的 address/dtype/scale/offset/min/max/stale_after/
  min_interval/emergency 配置；Web 设备卡片增加“点表”折叠区（只读）。
- **验收**：ASGI 用例断言字段齐全；页面能展开看到 address/dtype；
  不新增任何写路径。
- **预估**：1.0 人日。

### R7 · 文档一致性清扫

- **现状**（逐条）：
  - `harness-plan.md:23` “实测 OpenAI / DeepSeek / 通义”与 M4.6 未做矛盾；
  - `:398` 风险表“默认 pull”、`:416` D2“默认 pull、2s”，实际 `poll 1s`；
  - `:420` D6“1s 定时 flush”，实际每条记录立即 flush；
  - `policy-spec.md:163-169` 的待决 1/3 已有结论（D7/D5），未同步；
  - `architecture.md:146` “确认成功后立即作废”，实际在复核通过后、执行前标记 used。
- **改动**：按代码实测改文档；D2/D6/热更新/原子性在对应文档写“已定 + 结论”；
  token 语义二选一——改文档为“复核通过即作废”，或改代码为执行成功后才作废
  （建议改文档，理由：防止失败重放）。
- **验收**：逐条 grep 旧表述为空；`docs/harness-plan.md` §8 无“建议默认”残留。
- **预估**：0.5 人日。

### R8 · 补测试空白

- **token 过期**：monkeypatch `policy.engine.utcnow` 前移超过 `confirm_ttl_s`，
  断言 `gateway.confirm()` 返回 `rejected`（`rule_id=confirm_token`）。
- **`/api/confirm` 成功路径**：低阈值策略产生 pending → `POST /api/confirm` → applied；
  重放同一 token → 404。
- **`read --raw`**：临时 config 跑 CLI，断言输出含 address/dtype/word_order/read_at；
  little 字序设备给出对应原始字。
- **离线工具分发**：`EchoLLM` 增加脚本化工具调用（或新增 `ScriptedLLM` 仅测试用），
  断言 `chat --offline` 真的走一次 `skill → gateway → tool_result`。
- **验收**：以上 4 组用例全绿；总数从 200 增加到 ≥ 210。
- **预估**：1.0 人日。

### R9 · 死代码与未接线能力：接线或删除

- **现状**：
  - `PolicyEngine.watch_points()`（`engine.py:244`）只被测试调用；
    生产 poller 永远刷新全部点（`config.py:289-300`），>200 点时只 warning。
  - `Device.probe()`（`device.py:82`）无调用点；断线重连目前依赖下次读写失败。
  - `ShadowState.forget()`（`shadow.py:83`）、`AuditLog.since()`（`audit.py:409`）
    无生产调用。
- **改动（建议）**：
  - poller 在点数 > `max_full_poll_points` 时只刷新 `watch_points()` ∪ 可写点，
    并把被跳过的点标成 `stale`；阈值与策略进 `runtime.yaml`。
  - `Device.probe()` 接进 registry 的启动连接失败重试（有上限、不阻塞启动）。
  - `ShadowState.forget()` 在设备 `close()` 时调用；`AuditLog.since()` 用于
    `switchboard audit --since` 的内存查询分支。
  - 不做接线的能力直接删除，并在文档里说明理由。
- **验收**：poller 缩范围用例（>阈值时只读 watch_points）、设备 close 后影子状态清空、
  `audit --since` 与手工过滤结果一致；无未使用公开方法。
- **预估**：0.8 人日。

### R10 · 质量门前置

- **现状**：`.githooks/pre-push` 已就绪但 `core.hooksPath` 未设置；无 CI。
- **改动**：README/运维手册写明启用命令（一次性）；
  若仓库托管到 GitHub，增加 `.github/workflows/ci.yml` 跑 `check.py --full`；
  `check.py` 增加 `--format` 步骤（`ruff format --check`，先统一一次格式）。
- **验收**：`git push` 触发钩子；CI（若存在）绿；`check.py --full` 仍四步全绿。
- **预估**：0.3 人日。

---

## 4. 仅现场可关闭（两版计划都不改状态）

- M4.6 真模型冒烟（需要厂商 key）。
- M6.3 RTU 真实串口、M6.4 TCP 真设备、M6.5 8h 稳定性、M6.6 多主站现场现象。
- 物理急停按钮、验收记录签字、`v1.0.0` tag、最终归档。

这些项不得用 mock / 模拟结果替代验收。

---

## 5. v2 backlog（明确不在本版）

- 策略热更新（SIGHUP / 文件监听）。
- `ShadowState` 变更监听器与 WebSocket 推送（D9 的补做时机）。
- 多主站仲裁或写入权协商。
- OPC UA / MQTT / KNX 传输层。
- 账号体系、多租户、远程暴露加固。
- 跨设备事务回滚与场景 strict 模式。

---

## 6. 不变量与质量门

任何改动都不得违背 `CLAUDE.md` 五条约束与 `harness-plan.md` §3 的 I1–I8。
每项关闭前至少跑：

```powershell
.venv/Scripts/python scripts/check.py --full
```

新增写路径必须保留 `verify_readback=True` 语义；急停不得引入 LLM、确认或排队；
审计字段只增不改，旧 JSONL 必须仍可读。

---

## 7. 建议执行顺序

```text
第 1 批  R1、R2、R3          语义与现场工具的正确性，改动小、风险低
第 2 批  R4、R5、R7          可观测性、HTTP 契约、文档一致性
第 3 批  R6、R8              点表入口与测试补齐
第 4 批  R9、R10             维护性与质量门前置
```

合计约 5.4 人日（不含现场等待）。每批结束跑一次 `check.py --full`，
把实际输出回填到本文件的对应任务下，再进入下一批。

---

## 8. 本轮关闭记录（2026-12-09）

基线 `main` @ `3b8a6b0`；实施分支 `claude/great-chaum-96ef1f`。R1–R10 全部离线关闭。

| ID | 状态 | 证据（实际运行的测试 / 改动位置） |
|---|---|---|
| R1 | 关闭 | `gateway._execute()` 跳过回读时置 `ReceiptStatus.UNVERIFIED`；`test_gateway.py::test_skipped_readback_is_unverified`、`test_cli.py::test_set_no_verify_exits_nonzero`（退出码 1） |
| R2 | 关闭 | `cli._selftest` 检查项改为「审计记录完整且未降级」，降级时 FAIL；`test_cli.py::test_selftest_fails_when_audit_is_degraded`（退出码 1）、`test_selftest_passes_with_healthy_audit`（8/8） |
| R3 | 关闭 | `hardware_check --estop` 跟随 `--device`，报告新增 `estop_scope`；`test_hardware_check.py::test_estop_respects_device_filter`、`test_estop_without_device_still_covers_all` |
| R4 | 关闭 | `AuditRecord.decision_reason`（默认空串，旧 JSONL 可读）；`test_audit.py::test_decision_reason_is_recorded_for_allow_deny_and_confirm`、`test_old_jsonl_without_decision_reason_reads_as_empty`；Web 审计行显示判定原因 |
| R5 | 关闭 | `session_for()` 捕获 `SettingsError`→400、`LLMError`/`RuntimeError`→502，错误体带 provider；`test_server.py::test_unknown_provider_is_400`、`test_provider_without_key_is_502` |
| R6 | 关闭 | 新增 `GET /api/devices`（型号、传输层、`word_order`、`exclusive_write`、每点 address/dtype/scale/offset/min/max/stale_after/min_interval/emergency）；Web 设备卡片「点表（只读）」折叠区；`test_server.py::test_devices_endpoint_exposes_address_level_config`、`test_web_page_has_readonly_point_table`；无新增写路径 |
| R7 | 关闭 | `harness-plan.md`（决定 9、M2 flush、风险表、D2/D5/D6/D7）、`policy-spec.md`（token 作废时机、待决→已定、审计字段示例）、`architecture.md`（token 与刷新策略）已按代码实测对齐；旧表述 grep 为空 |
| R8 | 关闭 | token 过期、`/api/confirm` 成功 + 重放、`read --raw` big/little、`chat --offline` 工具分发；`EchoLLM(turns=...)` 仅用于离线演练与测试；pytest 200 → 224（审查修复后 226） |
| R9 | 关闭 | poller 超过 `max_full_poll_points` 只刷互锁条件点 ∪ 可写点；`connect_all()` 有界重试 + `Device.probe()`；`Runtime.stop()` 调 `ShadowState.forget()`；`audit --since` 内存分支走 `AuditLog.since()`；`test_r9_wiring.py`。被跳过的只读点不主动改写质量，按 `stale_after` 自然判陈旧——每 tick 强行标 stale 会把刚写入/刚读到的好读数打回旧值 |
| R10 | 关闭 | `check.py` 增加 `ruff format --check`；一次性统一格式（35 个文件）；`git config core.hooksPath .githooks` 已设置。仓库无远端，CI 条件未满足，未新增 `.github/` |

质量门（2026-12-09，本分支实际输出）：

```text
$ .venv/Scripts/python scripts/check.py --full
  PASS  pytest      43.4s
  PASS  ruff         0.1s
  PASS  format       0.1s
  PASS  mypy         0.4s
  PASS  selftest     0.4s
全部通过。
```

`pytest 226 passed`；`mypy 41 文件 0 错误`；`switchboard selftest 8/8`
（第 8 项现为「审计记录完整且未降级」，本次 15 条记录）。

### 代码审查后的修复（2026-12-09）

- 点表折叠区：展开状态存入 `state.openSpecs`，`refreshState` 每秒重建卡片后恢复，
  不再出现「展开 1 秒就自动合上」。
- selftest：审计健康度改在 `rt.stop()` 排空**之后**判定，排空超时/排空期间写盘失败
  也会 FAIL；新增 `test_cli.py::test_selftest_fails_when_audit_degrades_during_stop`。
- 跳过回读：影子状态由 `good` 改为 `stale`，未验证值不再被互锁与页面当成可信事实；
  `test_gateway.py::test_skipped_readback_is_unverified` 增加该断言。
- hardware_check：`estop_scope` 只在 `--estop` 时填写，只读报告不再声称急停范围。
- provider 切换：先建新会话、成功后再退役旧的，构造失败不再丢对话历史；
  新增 `test_server.py::test_failed_provider_switch_keeps_existing_session`。
