# harness 完成度评估与完善计划（第三版）

> 评估日期：2026-12-14
> 分支：`claude/gracious-mahavira-ea9dba`（基于 `main` @ `b088020`）
> 依据：`README.md`「当前边界」、`docs/harness-plan.md`（M0–M6 / D1–D9）、
> `docs/advance-plan.md`（v1 完成定义）、`docs/completion-plan.md`、
> `docs/completion-plan-2.md`（R1–R10）、当前工作区实测。
> 维护规则：每项关闭时补实际命令输出；没有证据的项不得标记完成。
> 与 `docs/harness-plan.md` 冲突时，先改那份再改这里。

---

## 0. 一句话结论

**代码侧的离线 v1 已经收敛**：核心链路、传输层、策略、审计、Agent、HTTP/CLI/Web
全部可用，`pytest 244 passed / ruff / mypy 41 文件 / selftest 9/9` 全绿。

仍有三类缺口：

1. **现场项**（真 TCP/RTU、8h、物理急停、验收签字）——本计划不处理，也不得用模拟替代。
2. **离线遗留项**：R6 只读点表未落地；M4.5 的 CLI 交互确认其实已实现但文档仍写「部分」；
   R7 个别旧表述、R10 格式门未收口。
3. **v2 离线能力**：策略热更新（D7）与写前预演已在 C1/C2 补做；实时推送（D9）
   已在 C9 补做（SSE），策略重载审计事件在 C8 补做。

本轮目标是**把第 2、3 类里可离线完成的部分做完**，让 harness 在现场只差硬件与签字。

---

## 1. 完成度评估（2026-12-14 实测）

### 1.1 分层状态

| 层 | 状态 | 证据 | 备注 |
|---|---|---|---|
| `models` / `errors` / `config` | 完成 | 406 + 104 + 443 行；档案/策略/场景装载期校验 | pydantic v2，NaN/Inf fail-closed |
| `transport` | 协议完成 | 27 项假 client + TCP 模拟 6 项 + RTU 模拟 3 项 | 真实 TCP/RTU 未联调（M6.3/M6.4） |
| `devices` | 完成 | 档案编解码、字序、resolver、量程/地址校验 | 真机字序未核对（M6.1 现场部分） |
| `state` | 完成 | 影子状态 + 单调时钟陈旧判定 + poller 退避 + 变更监听器/SSE（C9） | 无 |
| `policy` | 完成 | 四类规则正/反例、fail-closed、确认 token | 热更新未做（D7） |
| `gateway` | 完成 | 全局写锁、急停代次/闩锁、回读语义、预览缺失 | 本轮补 dry-run |
| `skills` | 完成 | 6 个内置 Skill（含场景、急停） | — |
| `agent` | 完成 | 真模型冒烟（DeepSeek，CLI + HTTP） | 传输层仍为 Mock |
| `audit` | 完成 | JSONL 轮转/恢复/降级/历史查询 | 策略重载事件暂只进日志 |
| `server` / `web` | 完成 | 21 项 ASGI 测试；Vue 3 构建产物入 wheel | 缺点表入口（R6） |
| `cli` | 完成 | 9 个子命令；`chat` 已有交互式 y/N 确认 | M4.5 文档需改为关闭 |
| 现场工具 | 完成（离线） | `hardware_check` / `word_order_probe` / `soak` / `archive_release` | 均未在真机运行 |

### 1.2 质量门（基线）

```text
pytest      244 passed
ruff        All checks passed
mypy        Success: no issues found in 41 source files
selftest    9/9 通过
```

`ruff format --check` 目前有 37 个文件会被重排。**本轮不把格式化门纳入质量门**：
一次性重排 37 个文件会淹没功能改动；等下一次纯格式化提交再单独做（见 §5）。

### 1.3 文档与代码不一致（实测）

| 位置 | 文档写法 | 代码事实 |
|---|---|---|
| `harness-plan.md:117` | M4.5「CLI 没有交互式 y/n」 | `cli.py` 的 `_chat_pending()` 已实现 `确认执行？[y/N]`（`24dffc6`） |
| `harness-plan.md:252` | 审计「定时 flush（默认 1s）」 | 每条记录立即写入，后台 writer 只是异步落盘 |
| `README.md`「还没有实现」 | 含「策略热更新」 | 本轮实现后应移除 |
| `completion-plan-2.md` R6 | 只读点表 | `/api/state` 不含 address/dtype/scale；无 `/api/devices` |

### 1.4 v1 完成定义对照（`advance-plan.md` §2）

| # | 完成定义 | 状态 |
|---|---|---|
| 1 | 真模型两轮工具调用 | ✅ 2026-12-14 DeepSeek，CLI + HTTP |
| 2 | TCP 真设备只读/写入/回读/审计/急停 | ⏳ 需硬件 |
| 3 | RTU 真串口（单/多从站、重连） | ⏳ 需硬件 |
| 4 | 现场 `word_order` 与地址基准 | ⏳ 需硬件 |
| 5 | 8h 连续运行 | ⏳ 需现场窗口 |
| 6 | 多主站最小方案 | ⏳ 现场现象未复现（离线已完成） |
| 7 | 审计导出与抽查 | 🟡 离线完成，现场 10 条未对 |
| 8 | 三条急停路径 | 🟡 CLI/HTTP 已测，物理按钮未验证 |
| 9 | 质量门全绿、文档一致 | ✅ 本轮继续维持 |
| 10 | 现场验收记录归档 | ⏳ 模板就绪，未填写 |

**结论**：离线 v1 可交付；现场 v1 未验收；v2 只做可离线验证的部分。

---

## 2. 本轮要解决什么

按「先正确、后可运维、再补体验」排序：

| ID | 任务 | 类别 | 影响 |
|---|---|---|---|
| C1 | 策略热更新（D7） | 运维能力 | 现场改 `policy.yaml` 不必重启，且失败保持旧策略 |
| C2 | 写前预演 `set --dry-run` | 现场安全 | 不碰硬件就能看到会被哪条规则放行/拒绝/要求确认 |
| C3 | 只读点表 `GET /api/devices` + Web 折叠区 | 功能缺口（R6） | 现场核对 address/dtype/scale/word_order 不必翻 YAML |
| C4 | 确认复核收紧 | 正确性 | 确认后若命中**新的**确认规则，拒绝而不是直接执行 |
| C5 | `switchboard policy check` | 运维能力 | 热更新前先离线校验策略引用，避免把坏配置推给运行中的服务 |
| C6 | 文档与质量门对齐 | 一致性 | M4.5 关闭、flush 表述、README 边界、运维手册 |
| C7 | 回归与集成 | 质量 | 全量测试 + 前端构建 + wheel 静态资源检查 |
| C8 | 策略重载写入 JSONL 审计事件 | 可追溯性 | 重载成功/失败都留独立事件，旧 JSONL 仍可读 |
| C9 | ShadowState 变更监听器 + SSE 推送（D9） | 实时性 | 页面从 1s 轮询升级为服务端推送；SSE 正常时 5s 对账，断线自动回退 1s 轮询 |
| C10 | M6 离线 TCP 现场演练 | 现场准备 | 按档案起真实 Modbus TCP 从站，跑字序/写入/回读/急停/soak；**不关闭**真机项 |

明确不做（保持 v2 边界）：

- WebSocket 推送（当前用 SSE；若将来需要双向通道再补）。
- 多主站仲裁、OPC UA/MQTT/KNX、账号体系、跨设备事务回滚。
- RTU/TCP 真机、8h、物理急停、验收签字。
- `ruff format` 一次性重排。

---

## 3. 任务与验收

### C1 · 策略热更新（D7）

**契约**

- `PolicyEngine.reload(config: PolicyConfig) -> None`：原子替换配置；失败前不得改动旧配置。
- `Runtime.reload_policy() -> PolicyConfig`：同步装载 + 校验（可被 CLI/测试调用）。
- `Runtime.reload_policy_async() -> PolicyConfig`：在 `asyncio.to_thread` 里读文件，
  在事件循环内原子替换；坏 YAML/坏引用抛 `PolicyConfigError`，旧策略继续生效。
- `POST /api/policy/reload`：调用 `reload_policy_async()`，返回
  `{ok, rules, confirm_threshold, max_points_per_command}`；配置错误 400。
- `GET /api/health` 增加 `policy` 摘要（规则数、确认阈值、上限），便于确认重载已生效。

**安全语义**

- 装载期校验引用（`load_policy(path, registry)`）：不存在的设备/点直接拒绝。
- 重载不改变确认 token 的签名密钥；`confirm()` 仍按**当前**策略复核。
- `policy.yaml` 缺失、或装载后一条规则都没有而当前策略非空时，同样按失败处理：
  启动时容忍缺失是离线语义，运行中的热更新不能把互锁/确认静默清空（fail-open）。
- 重载只能由本机/带 token 的 HTTP 调用触发；不引入文件监听线程。

**验收**

- `policy.yaml` 合法改动 → 新规则立即生效（同一 engine 对象）。
- 非法改动（坏 YAML / 引用不存在点）→ 抛错、旧策略仍按原规则判定。
- `/api/policy/reload` 成功 200、坏配置 400、未授权 401。
- 测试不得依赖真实文件写入生产 `config/`；使用 `tmp_path` 复制配置。

### C2 · 写前预演（`set --dry-run`）

**契约**

- `CommandGateway.preview(command, *, risk=LOW) -> PolicyDecision`：
  在写锁内刷新互锁条件点 → 用当前快照判定 → 返回决策。
  **不写硬件、不写审计、不写 `_last_writes`、不生成待确认记录。**
- `switchboard set DEVICE POINT VALUE --dry-run`：打印目标、判定、规则与理由；
  allow 退出 0，deny/confirm 退出 1（脚本可用来做前置检查）。
- 急停闩锁生效时，预演返回 deny（`estop_latch`）。

**验收**

- 预演 allow/deny/confirm 三种路径各一条用例。
- 断言预演前后：mock 写入计数不变、审计条数不变、影子状态值不变。
- 不新增任何写入路径；预演不调用 `_execute`。

### C3 · 只读点表（R6）

**契约**

- `GET /api/devices` 返回设备型号与点表，只读：
  ```json
  {
    "devices": [{
      "id": "relay_board_1", "name": "...", "transport": "...",
      "word_order": "big", "exclusive_write": true, "connected": true, "mock": true,
      "points": [{
        "name": "relay_3", "label": "3号照明回路", "kind": "coil",
        "address": 2, "dtype": "bool", "scale": 1.0, "offset": 0.0,
        "unit": null, "writable": true, "min": null, "max": null,
        "stale_after_s": 5.0, "min_interval_s": 0.5,
        "emergency_stop": true, "emergency_value": false
      }]
    }]
  }
  ```
- Web 设备卡片增加「点表」折叠区，只读展示 address/dtype/scale/量程/字序/独占写。
- 不新增写路径；数据只来自已装载的 `DeviceProfile`。

**验收**

- ASGI 用例断言字段齐全、`address`/`dtype`/`word_order`/`exclusive_write` 与档案一致。
- 前端 `npm run test`、`npm run build` 通过；构建产物包含点表代码。
- 页面展开后不发起写请求（只读）。

### C4 · 确认复核收紧

**现状**：`gateway.confirm()` 复核只把 `DENY` 当失败；如果签发 token 之后新增了一条
`require_confirm` 规则，复核结果是 `CONFIRM`，代码仍会直接执行。这等于用旧确认绕过新规则。

**改动**：复核结果非 `ALLOW` 一律拒绝（`DENY` 保持原文案，`CONFIRM` 提示重新发起）。

**验收**：新增用例——签发 token 后热更新策略加入一条 scoped `require_confirm`，
`confirm()` 返回 `rejected`，硬件写入计数不变。

### C5 · `switchboard policy check`

**契约**：只装载与校验 `policy.yaml`（含设备/点引用），不连接设备、不启动运行时；
合法退出 0，非法退出 2 并打印具体规则/点位。供现场在调用热更新接口前自检。

**验收**：合法配置 0；引用不存在点退出 2；坏 YAML 退出 2。

### C6 · 文档与质量门对齐

- `harness-plan.md`：M4.5 改为「关闭」（注明 `24dffc6` 的 `_chat_pending`）；
  审计 flush 表述改为「立即 flush、后台异步落盘」；D7 改为「已实现（HTTP 热更新）」。
- `README.md`：命令表加 `policy check`、`set --dry-run`；「还没有实现」移除策略热更新；
  「当前边界」补 `GET /api/devices` 与 `POST /api/policy/reload`。
- `CLAUDE.md`：M6 状态补本轮收口项。
- `docs/ops-runbook.md`：热更新步骤、失败回退、预演检查。
- `docs/v1-delivery-review.md`：离线交付物补本轮内容（现场项仍不关闭）。
- `docs/completion-plan-2.md`：R6/R7/R10 标记关闭或写明遗留。

### C7 · 回归与集成

```powershell
.venv/Scripts/python scripts/check.py --full
cd frontend; npm run test; npm run build
```

- 全量 pytest ≥ 254（新增不少于 10 项）。
- ruff / mypy / selftest 全绿。
- 前端测试与构建全绿；`src/switchboard/web/` 产物更新。
- 构造 wheel，确认 `web/index.html` 与哈希资源入包。

### C8 · 策略重载写入 JSONL 审计事件

**现状**：`policy_reload` 只进结构化日志，审计文件里查不到「谁在什么时候改了策略」。

**契约**

- `AuditRecord` 增加 `kind`（`command`/`event`）、`event`、`event_data`，新增
  `ReceiptStatus.EVENT`；旧 JSONL 缺这些字段时按 `command` 记录解析。
- `AuditLog.record_event(event, actor=..., detail=..., data=...)`：事件独立成行，
  `status=event`，`device`/`point` 为空，`requested=None`。
- `Runtime.reload_policy(_async)` 成功记 `policy_reload`（含规则数与 rule_ids），
  失败记 `policy_reload_failed`（含错误文本）后按原语义抛错、旧策略保留。
- `/api/policy/reload` 回执带 `audit_degraded`；`/api/audit` 与 CLI `audit` 原样输出事件行。

**验收**：事件 JSONL 往返、旧 command 行兼容、成功/失败各一条 Runtime 事件、
前端审计面板能显示事件而不是 `.null`。

### C9 · ShadowState 变更监听器 + SSE 推送（D9）

**契约**

- `ShadowState.add_listener/remove_listener`，回调收到 `ChangeEvent`
  （`device_id`/`point`/`previous`/`current`/`changed_at`）；只在值或质量变化时通知，
  监听器异常不得打断状态更新。
- `ShadowBroadcaster`（`state/stream.py`）：每个订阅者一个有界队列，慢订阅者丢最旧
  事件；`stream()` 调用时即注册订阅（端点据此先订阅再取快照），空闲时产出 `None`
  作为心跳；`close()` 移除监听器并唤醒等待中的流。
- `GET /api/events`（SSE）：`hello` → `snapshot`（全量读数）→ `state`（单点变化）；
  15s 无事件发 `: ping`；沿用 `/api/*` 的 Bearer 鉴权。
- 前端用 `fetch` 读流（`EventSource` 不能带 Authorization）；收到 `state`/`snapshot`
  后不可变更新 `devices`，质量与局势字段以服务端为准；SSE 正常时 `/api/state`
  降为 5s 对账，断开时恢复 1s 轮询并按指数退避重连（3s → 30s）。

**验收**：监听器单测（首值/值变/质量变/异常隔离/移除）、广播器单测（投递/心跳/丢旧）、
SSE 首帧与快照、带 token 的鉴权、前端纯函数与构建全绿。

### C10 · M6 离线 TCP 现场演练

**现状**：真机未到，但 P1/P2 的命令路径可以对着真实 Modbus TCP 从站先跑一遍。

**契约**

- `scripts/sim_device.py`：按设备档案起真实 pymodbus TCP 从站，点表地址/dtype/
  scale/字序/初值全部来自 YAML；`--fail-writes` 模拟“写成功但值不变”，
  `--exception-code` 模拟从站异常；`--emit-config` 写一份指向模拟器的配置副本。
- `scripts/field_rehearsal.py`：一条命令完成“起模拟器 → 字序核对 →
  hardware_check 写入/回读/急停 → soak”，JSON + Markdown 证据落
  `docs/field/evidence/tcp-rehearsal.*`。
- **边界**：不替代 M6.3–M6.6 真机、8h、物理急停与验收签字；报告首行标注离线性质。

**验收**：`tests/test_sim_device.py` 3 项（读/写、fail-writes 的 verify_mismatch、
异常码）与 `tests/test_field_rehearsal.py` 1 项通过；120s 演练无 Task 泄漏与审计坏行。

---

## 4. 落地方式（并行边界）

按**文件所有权**拆并行，避免两个写者碰同一文件：

| 工作流 | 文件 | 依赖 |
|---|---|---|
| 核心（主会话） | `policy/engine.py`、`config.py`、`gateway.py` | — |
| 服务端 | `server.py`、`tests/test_server.py` | C1 核心接口 |
| 前端 | `frontend/src/**`、`frontend/tests/**` | C3 JSON 契约 |
| CLI | `cli.py`、`tests/test_cli_*.py` | C1/C2/C5 契约 |
| 核心测试 | `tests/test_policy_reload.py`、`tests/test_gateway_preview.py` | 核心接口 |

顺序：主会话先落地 C1/C2/C4 核心与契约 → 并行派发服务端、前端、CLI、核心测试 →
主会话集成、补文档、跑全量质量门。

---

## 5. 遗留与后续（不在本轮）

- `ruff format` 一次性重排 + `--format` 门（单独提交，避免功能 diff 被淹没）。
- WebSocket 推送（SSE 已覆盖当前单页消费；双向通道列入 v3 备选）。
- 多主站仲裁、OPC UA/MQTT/KNX、账号体系、跨设备事务回滚。
- M6.3/M6.4/M6.5/M6.6 现场项与物理急停、验收签字、`v1.0.0` tag。

---

## 6. 执行记录

> 每项关闭时在此补实际命令输出；无证据不得标记完成。

| ID | 状态 | 证据 |
|---|---|---|
| C1 | 关闭 | `PolicyEngine.reload` + `Runtime.reload_policy(_async)` + `POST /api/policy/reload`；`tests/test_policy_reload.py` 4 项、`tests/test_server.py` 25 项（含 400/旧策略保持）；坏 YAML 已统一为 `PolicyConfigError` |
| C2 | 关闭 | `CommandGateway.preview()` + `set --dry-run`；`tests/test_gateway_preview.py` 6 项断言无写入/无审计，`tests/test_cli_dry_run.py` 4 项覆盖 allow/deny/confirm |
| C3 | 关闭 | `GET /api/devices`（`tests/test_server.py` 字段断言）+ Web「点表」折叠区（`frontend/tests/devicePanel.test.ts` 2 项）；`npm run test` 28 项、`npm run build` 通过 |
| C4 | 关闭 | `confirm()` 使用 `ignore_confirm_rule` 复核；`test_confirm_succeeds_while_its_issuing_rule_still_exists` 与 `test_confirm_cannot_bypass_a_newly_added_confirm_rule` 通过 |
| C5 | 关闭 | `switchboard policy check`；`tests/test_cli_policy.py` 3 项（合法 / 引用不存在点 / 坏 YAML） |
| C6 | 关闭 | `harness-plan.md` M4.5 改关闭、flush/D7 更新；README、CLAUDE.md、`ops-runbook.md`、`v1-delivery-review.md`、`completion-plan-2.md` 同步 |
| C7 | 关闭 | `scripts/check.py --full`：pytest 319 passed / ruff / mypy 43 文件 / selftest 9/9；`npm run test` 56 passed；`uv build --wheel` 产物含 `web/index.html`、`index-B2o07Y-G.js`、`index-BN58AX6z.css` |
| C8 | 关闭 | `AuditRecord.kind/event/event_data` + `ReceiptStatus.EVENT` + `AuditLog.record_event`；`Runtime.reload_policy(_async)` 成功/失败均落事件；`tests/test_audit_events.py` 5 项（含 `/api/audit` 可见性） |
| C9 | 关闭 | `ChangeEvent` + 监听器、`ShadowBroadcaster`、`GET /api/events`、前端 fetch 流 + 5s 状态对账（质量以服务端为准，不本地判陈旧）；后端 `test_state_stream.py` 8 项 / `test_server_events.py` 2 项，前端 56 项、`npm run build` 通过 |
| C10 | 关闭（离线） | `scripts/sim_device.py` + `scripts/field_rehearsal.py`；`test_sim_device.py` 4 项、`test_field_rehearsal.py` 1 项；[`tcp-rehearsal.json`](field/evidence/tcp-rehearsal.json) 120s/60 写/无泄漏；真机项仍开放 |
