# 电控智能体 harness 搭建计划

> 状态：v1 草案（2026-12-07）
> 维护规则：每个里程碑关闭时，把「验证证据」补成实际命令输出；没有证据的项不得标记完成。
> 相关文档：`README.md`（设计立场）、`docs/architecture.md`（分层与待决）、
> `docs/skill-spec.md`、`docs/policy-spec.md`、`docs/device-profile-spec.md`、`CLAUDE.md`（工程约定）、
> `docs/advance-plan.md`（M6 收尾与 v1 交付的执行排期）。

---

## 0. 已确认的决定（2026-12-07）

| # | 决定 |
|---|---|
| 1 | 验收环境：虚拟设备（Mock + 进程内 TCP 回环），无真机；RTU 只做假 client 覆盖 |
| 2 | 交互形态：CLI + HTTP API + 极简 Web（C 范围） |
| 3 | Web 范围：对话、设备状态、急停、审计流水、确认弹窗、场景快捷、策略命中、设备型号管理、右侧可滚动分析栏（功率/用电/电压/电流折线、实时热力图与设备状态）；浅色极简；源码在 `frontend/`，采用 Vue 3 + TypeScript + Vite，构建产物随 wheel 分发（原“无构建链”决策已调整） |
| 4 | 型号管理：只读型号/点表 + 虚拟设备初值与故障注入；不写 YAML、不热重载 |
| 5 | 状态刷新：后台 poll 1s；pull 可切；读失败保留最后值并标 error/stale |
| 6 | 审计失败：降级继续；`audit_ok=False` + Web 告警条 + CLI 非零退出；32MB 轮转留 10 份 |
| 7 | 场景失败：尽力而为 + 如实报告；不回滚、不做 strict |
| 8 | 二次确认：一次操作一个确认框；token 单次、单点、120s；确认前展示详情 |
| 9 | 模型接入：第三方 OpenAI 兼容网关，协议级兼容 + 能力开关；离线回环测试通过，真模型冒烟已通过（DeepSeek，2026-12-14，CLI + HTTP 两轮）；不自建网关 |
| 10 | 模型切换：页面顶部 provider/model 下拉，切换即新开会话；CLI 对应 `--provider/--model` |
| 11 | 账号：不做；默认只监听 127.0.0.1，非本机地址必须带 token |
| 12 | 节奏：先搭框架、测试后置；一周内出可演示骨架 |

覆盖关系：§5 的任务顺序不变，但第 1 周只做「可演示骨架」；完整测试矩阵、真实厂商冒烟
与现场验收顺延（`word_order` 的档案级支持已离线完成，见 M6.1）。审计降级的判定是
「落盘端未接受记录」（打开失败 / 队列满 / 写盘失败），不要求同步确认已落盘。

---

## 1. 目标与完成定义

### 1.1 这个 harness 要解决什么

把「用户的一句话」变成「现场设备上一次可审计、可拦截、可回读校验的动作」，并且让这条链路上
**没有第二个写入口**。

```
用户文本 → Agent 循环 → Skill（意图） → DeviceCommand → CommandGateway（唯一写口）
         → PolicyEngine（判定） → Device（编解码） → Transport（Modbus） → 硬件
         → 回读校验 → ShadowState（带质量） → AuditLog
```

### 1.2 v1 完成定义（全部满足才算交付）

- [ ] 自然语言经真实模型驱动，能完成开关、调光、抄表、场景四类操作；模型看不到任何寄存器地址。
- [x] 所有写操作经过 `CommandGateway.write()/write_many()`，`rg "device.write_point|transport.write" src` 只能命中 gateway/device 内部。
- [x] 写后回读不一致必须返回 `verify_mismatch` 并进审计，不能静默当成功。
- [x] 策略四类规则（range / interlock / min_interval / require_confirm）各有正例与反例测试；
      互锁在状态不可信时 fail-closed。
- [x] 急停是同步确定性路径：不调模型、不排队、不要求确认；CLI 与 HTTP 都能触发。
- [x] 影子状态每个读数带 `read_at` 与 `quality`；后台刷新可配置，关闭时行为与当前一致。
- [x] 审计记录 append-only 落盘，进程重启后仍可查；单条记录能回答「谁、何时、对哪个点、想做什么、被哪条规则拦下、回读是什么」。
- [ ] 传输层：Mock / Modbus TCP / Modbus RTU 全部可用；TCP 有回环集成测试；RTU 有真实串口验收记录。
      （TCP 回环与真实协议模拟已过；RTU 真实串口未验收）
- [x] 一键验证：`pytest` + `ruff` + `mypy` + `switchboard selftest` 全绿。
- [x] 文档与代码一致：README 的「已实现/未实现」清单、CLAUDE.md 的实现顺序状态、各 spec 的待决项都有结论。

### 1.3 不在 v1 范围

- OPC UA / MQTT / KNX 等其他协议（`transport/` 已留扩展点）。
- 多租户、用户体系、Web 前端。
- 策略热更新已提前实现（`POST /api/policy/reload`，第三版 C1）；SIGHUP/文件监听仍未做。
- 实时推送（ShadowState 变更监听器 + SSE）已在第三版 C9 补做；WebSocket 仍未做。
- 跨设备事务回滚（当前语义是「尽力而为 + 如实报告部分成功」）。

---

## 2. 当前基线（2026-12-08 实测）

| 层 | 状态 | 证据 / 缺口 |
|---|---|---|
| `transport/` | Mock、TCP、RTU 已实现 | 26 项假 client 测试（含共享串口下兄弟从站重建 client、缺 pyserial 归一化）；真实 pymodbus TCP 模拟 6 项、RTU 运行时模拟 3 项；RTU 未上真实串口 |
| `devices/` | 档案编解码、点表、resolver、字序完成 | 档案级 `word_order: big|little`（只影响 int32/uint32/float32，默认 big）；`tests/test_word_order.py` 7 项覆盖编解码、`Device` 读写传递、mock 初值预置与默认值 |
| `state/` | 影子状态 + quality + 后台 poll | `tests/test_state.py` 12 项：陈旧判定不吞 error、poller 生命周期无残留 task、读失败不打死轮询、失败后互锁仍 fail-closed；`mode: pull` 可切 |
| `policy/` | 四类规则、短路判定、fail-closed | `tests/test_policy_rules.py` 8 项正/反例矩阵；`tests/test_policy_watch_points.py` 3 项覆盖 `watch_points()`；确认 token 单次使用 |
| `gateway.py` | 单点/批量写、回读、confirm、急停 | `staleness` 暴露每点陈旧阈值；审计降级时回执 `audit_ok=False`；非独占设备回读不一致仍返回 `verify_mismatch`，但回执 `warning` + 审计 `warning`（不做仲裁）；`tests/test_gateway.py` 覆盖独占/非独占两路与急停跳过互锁 |
| `skills/` | 6 个内置 Skill（含 `set_scene`；`emergency` 不暴露给模型） | `Skill[Args]` 泛型化（`run()` 拿得到具体字段）；`tests/test_scene.py` 6 项：顺序、未知场景、部分失败 2/3 如实报告、批次超限一条不下发 |
| `agent/` | 循环、会话、Anthropic + OpenAI 兼容适配器（测试用 `StaticLLM` 假模型） | `tests/test_agent.py` 14 项（脚本化假模型）：错误回灌、同轮串行、`max_steps`、token 不进 tool_result；系统提示改为**读取时判陈旧** |
| `audit.py` | 内存 + JSONL 落盘 | `tests/test_audit.py` 8 项：字段完整、重启追加、轮转不丢记录、目录不可写时只降级不回滚、非独占 `warning` 落进 JSONL |
| `server.py` + `web/` | HTTP API + 极简页面 | `tests/test_server.py` 12 项：健康/状态/对话/场景/急停/确认 404/故障注入/非本机无 token 拒启与 401/little 字序档案经 `/api/mock/seed` 写入后回读正确/未配置密钥时明确报错 |
| `cli.py` | 9 个子命令 | `read --raw` 打印原始字/地址/字序/`read_at`；`selftest` 新增「场景批量执行」，现 8 个环节；回执打印 `[告警]`；`audit --file/--tail/--since/--json/--export` 可查历史 JSONL |
| `scripts/hardware_check.py` | 现场验收脚本（M6.7） | 默认只读；`--expect-raw` / `--expect` 核对，`--write` 走 `CommandGateway` 且强制写后回读，`--estop` 可选，文本/JSON 报告；无跳过回读的开关；`tests/test_hardware_check.py` 5 项子进程回归（只读不写、期望值失败非零退出、写入+急停、little 字序）；**尚未在真机运行** |
| `scripts/word_order_probe.py` | 字序核对（P1.5） | 只读 32 位点，按 big/little 解码并与已知值比对；`tests/test_word_order_probe.py` 6 项；**真机未核对** |
| `scripts/soak.py` | 稳定性浸泡（P2.1） | poll + 可选周期写入，采样 Task/内存/审计；60s mock + 120s 真实 TCP 演练无 Task 泄漏；**8h 未跑** |
| `scripts/sim_device.py` / `field_rehearsal.py` | 离线 TCP 现场演练（C10） | 按档案起真实 pymodbus TCP 从站，串起字序/写入/回读/急停/soak；`tests/test_sim_device.py` 3 项、`tests/test_field_rehearsal.py` 1 项；**真机未接** |
| `scripts/archive_release.py` | 交付归档（P3.4） | 配置/文档/证据/构建产物 + SHA256 manifest；`tests/test_p3_delivery.py` 1 项 |
| 模拟证据 | P1 / P2 | `tests/test_p1_simulation.py` 6 项（真实 TCP）、`test_p1_rtu_simulation.py` 3 项、`test_p2_drills.py` 3 项 |
| 工程基线 | tag `v0.9.0-m6-offline` | 后续 P0.2–P3 提交见 `docs/advance-plan.md` §11；`scripts/check.py` 一条命令跑四步；`uv.lock` 已生成；`mypy src/switchboard` 0 错误 |

**当前一键验证结果（2026-12-08 实测）**

```
.venv/Scripts/python scripts/check.py --full
  pytest      200 passed
  ruff        All checks passed
  mypy        Success: no issues found in 41 source files
  selftest    8/8 通过
```

**里程碑关闭情况（2026-12-08）**

| 里程碑 | 状态 | 证据 |
|---|---|---|
| M0.2 `scripts/check.py` | 关闭 | `--full` 一条命令跑 pytest→ruff→mypy→selftest，四步全绿 |
| M0.3 mypy 归零 | 关闭 | `Skill` 泛型化（只动类型）+ anthropic 缺库豁免；41 文件 0 错误 |
| M0.4 依赖锁定 | 关闭 | `uv lock` 生成 `uv.lock`（42 包，`[modbus]` 含 pyserial） |
| M0.5 pymodbus 版本窗口 | 关闭 | `pyproject.toml` 注释写明 >=3.8 `device_id` / 3.6–3.7 `slave` 兼容 |
| M1.1 ShadowState 变更监听器 | 关闭（第三版 C9） | `ChangeEvent` + `add/remove_listener`；只在值/质量变化时通知。消费者：`ShadowBroadcaster` → `GET /api/events`（SSE）。`tests/test_state_stream.py` 5 项 |
| M1.2 `watch_points()` | 关闭 | `tests/test_policy_watch_points.py` 3 项：多规则去重、无互锁为空集、条件点汇总 |
| M1.3–M1.5 poller 生命周期 / Runtime 装配 / fail-closed 回归 | 关闭 | `tests/test_state.py` 12 项 |
| M2.1–M2.4 审计 sink / 生命周期 / 降级 / 轮转 | 关闭 | `tests/test_audit.py` 8 项（含非独占 `warning` 落盘） |
| M2.5 CLI 查询 | 关闭 | `tests/test_audit_cli.py` 14 项：`audit --file/--tail/--since/--json/--export`，坏行与坏参数有回归 |
| M3.2–M3.5 场景组装 / 部分失败 / 整批边界 / 回读不一致 | 关闭 | `tests/test_scene.py` 6 项 |
| M4.1–M4.4 假模型 / 错误回灌 / 串行 / 上下文质量 | 关闭 | `tests/test_agent.py` 14 项 |
| M4.5 确认回路 | 关闭 | HTTP `/api/confirm` + token 单次/单点/120s；CLI `chat` 在产生待确认操作时弹出 `确认执行？[y/N]`（`cli._chat_pending()`，`24dffc6`），y 才调用 `gateway.confirm()`，模型拿不到 token；跨进程仍可用同一 `SWITCHBOARD_CONFIRM_SECRET` 下的 `set --confirm TOKEN` |
| M4.6 真模型冒烟 | 关闭（真模型） | 2026-12-14 DeepSeek（`deepseek-chat`，OpenAI 兼容口）：CLI `chat` 两轮（开→关客厅灯、读电表电压/总功率）与 HTTP `/api/chat` 两轮（走廊灯开→关+读数）均完成写后回读；水泵 `relay_7` 命中 `CF-pump` 返回待确认，`/api/confirm` 回执 `applied` + `verified` + `audit_ok`，同一 token 重放 404。传输层仍是 Mock，真机未接；另固化 `qa/library.yaml` 20 条问答回归（见 `docs/qa-suite.md`） |
| M5.5 HTTP 端点与鉴权 | 关闭 | `tests/test_server.py` 12 项（含 little 字序档案经 `/api/mock/seed` 写入后回读、缺密钥时的错误路径）；设置界面后端 `/api/settings/providers`（列表 / 增改 / 删除 / 设默认 / 连通性探测），`tests/test_settings.py` 23 项 + `tests/test_secrets.py` 9 项：覆盖层字段级合并、密钥存系统凭据库（env 优先、明文不落文件、删除清条目、旧明文启动时迁库）、接口不回显明文、写前校验不落盘、基线文件不被改写、探测失败返回 200+ok:false |
| M6.1 `word_order` | 关闭（离线） | 档案级 `big|little`；`tests/test_word_order.py` 7 项：float32/int32/uint32 往返、16 位不受影响、`Device` 读写传递、mock 初值预置、默认 big；另有 `tests/test_server.py` 的 `/api/mock/seed` 字序回归。编解码与调用点已覆盖，真机字序未核对 |
| M6.2 地址基准核对（工具/文档部分） | 关闭（离线） | `address` 明确为 0-based 协议地址；`switchboard read --raw` 与 `hardware_check.py --expect-raw` / `--expect` 提供核对入口。现场已知寄存器核对未做 |
| M6.3 RTU 真串口 | 未做（真机） | 需真实串口 / RS-485 硬件；`[modbus]` extra 已包含 pyserial；假 client 单测 + `tests/test_p1_rtu_simulation.py` 3 项（同口多从站、读超时重连、写不重放）。新增的 TCP 模拟器不覆盖串口时序与校验 |
| M6.4 TCP 真设备 | 未做（真机） | 需真实设备；`tests/test_p1_simulation.py` 6 项真实 TCP 模拟。新增 `scripts/sim_device.py`（按档案起真实 pymodbus TCP 从站）+ `scripts/field_rehearsal.py`：120s 演练中字序核对、写入/回读/急停（9 回路）全部通过；仍不是真设备与真实总线 |
| M6.5 8h 稳定性 | 未做（8h） | 60s mock 加速浸泡 + 120s 真实 TCP 浸泡（poll 0.2s、60 次写入、60 条审计）：无 Task 泄漏、无审计降级/坏行；8h 真机未跑 |
| M6.6 多主站冲突（最小方案） | 关闭（离线） | `exclusive_write: false` 时回读不一致仍为 `verify_mismatch`，但 `CommandReceipt.warning` 非空、审计记录带 `warning`、CLI 显示 `[告警]`；`tests/test_gateway.py` 与 TCP 模拟多主站用例覆盖。现场多主站现象未复现，不做仲裁 |
| M6.7 验收脚本 | 关闭（脚本） | `scripts/hardware_check.py` 已实现：默认只读，写入走 `CommandGateway` 且强制回读；`tests/test_hardware_check.py` 5 项离线回归；尚未在真机运行，无现场报告 |

**已手工走通（不是推断）**

- OpenAI 假网关两轮：tools 转换 → `set_switch` → tool_result 回灌 → 最终答复
- `set_scene home`：3/3 applied，影子状态 relay_1/relay_2=开、dim_1=60
- 确认 token：单次生效，重放 rejected；tool_result 中不含 token
- 审计：selftest 运行后 JSONL 文件条数随操作递增（含场景的 3 条）；路径不可写时写入仍 applied、`audit_ok=False`
- Web：`serve` 启动后 `/`、`/api/state`、`/api/scenes/home`、`/api/estop`、
  `/api/mock/*`、`/api/audit` 全部通过；页面在 1440×1000 下三区完整可见
- 真模型冒烟（2026-12-14，DeepSeek `deepseek-chat` 经 OpenAI 兼容口）：CLI `chat` 两轮
  「开客厅灯 → 关灯 + 读电压/总功率」；HTTP `/api/chat` 两轮（同 session，走廊灯开 → 关 + 读数）。
  审计新增两条 `actor=agent:session-*` 记录，`prev` 与 `final` 随真实写入翻转且 `verified:true`。
  水泵 `relay_7` 触发 `CF-pump` 待确认，`/api/confirm` 回执 `applied`/`verified`/`audit_ok`，
  同一 token 重放返回 404（单次性成立）

---

## 3. 不变量（任何里程碑都不得违背）

| # | 不变量 | 检查方式 |
|---|---|---|
| I1 | 模型碰不到寄存器；Skill 只认信号名 | 代码评审 + `rg "transport\|device\." src/switchboard/skills` |
| I2 | 唯一写入口是 `CommandGateway` | `rg "write_point\|transport.write" src` 只出现在 gateway/device 内部 |
| I3 | 写后必回读，不一致按失败处理 | `verify_readback` 默认 True；有 verify_mismatch 测试 |
| I4 | 急停不引入 LLM / 确认 / 排队 | `emergency_stop()` 单测：跳过互锁与频率，保留量程 |
| I5 | 读数带 `read_at` 与 `quality` | `PointReading` 模型 + 上下文快照 |
| I6 | 互锁 fail-closed | 缺读数 / stale / error 都按条件成立处理 |
| I7 | 读可重试，写绝不重放 | transport 单测：写超时只尝试一次 |
| I8 | pymodbus 是可选依赖 | 未安装时 mock 链路与测试仍可运行 |

---

## 4. 里程碑总览

| 里程碑 | 目标 | 依赖 | 预估 | 退出标准 |
|---|---|---|---|---|
| M0 | 基线固化与质量门 | — | 0.5 人日 | 改动提交；一键检查脚本可跑；mypy 归零或有明确豁免清单 |
| M1 | 策略互锁的状态订阅 | M0 | 2 人日 | 可配置后台刷新；变更事件可观察；fail-closed 不变；无任务泄漏 |
| M2 | 审计持久化 | M0 | 1.5 人日 | JSONL append-only + 轮转；重启可查；落盘失败可感知 |
| M3 | 场景 Skill | M2（审计串起来） | 1.5 人日 | `set_scene` 端到端；整批判定；部分失败如实报告 |
| M4 | Agent 层硬化与确认回路 | M3 | 2 人日 | 脚本化 LLM 测试；高危操作人工确认；真模型冒烟通过 |
| M5 | HTTP 交互面 | M4 | 2 人日 | `/api/chat`、`/api/estop`、`/api/state`、`/api/audit` 可用且有测试 |
| M6 | 现场联调与验收 | M1–M5 + 硬件 | 3 人日（含等待） | TCP/RTU 真机验收记录；8h 稳定性；审计文件完整 |

合计约 12.5 人日（不含硬件等待与返工）。M0–M5 可独立于硬件完成。

---

## 5. 详细任务

### M0 基线固化与质量门（0.5 人日）

| ID | 任务 | 文件 | 验收 |
|---|---|---|---|
| M0.1 | 提交本轮 transport 改动，提交信息写清 pymodbus 适配与写不重试的取舍 | git | `git log` 可回溯；工作区干净 |
| M0.2 | 新增 `scripts/check.py`（或等价入口），顺序跑 pytest → ruff → mypy；失败非零退出 | `scripts/check.py`、README | 一条命令复现全部检查 |
| M0.3 | 修掉 26 个 mypy 历史错误：Skill 参数用 `cast`/泛型化、补 `types-PyYAML`、`session.history` 标注、`cli` 的 LLM 变量类型 | 多个 | `mypy src/switchboard` 退出 0 |
| M0.4 | 依赖锁定：生成 `uv.lock`，README 写明使用 `.venv/Scripts/python` | `uv.lock`、README | 新机器按 README 可复现全部测试 |
| M0.5 | 明确 `pymodbus` 版本窗口（>=3.8 支持 `device_id`；3.6/3.7 走 `slave` 兼容路径），在 `pyproject.toml` 注释 | `pyproject.toml` | 安装 3.16 与 3.7 时测试行为一致（3.7 可选验证） |

**风险**：mypy strict 下改历史代码容易夹带行为变化。约束：只加类型、不改逻辑；每改一个模块跑一次该模块测试。

---

### M1 策略互锁的状态订阅（2 人日）

目标：让互锁条件点的状态**持续新鲜**，而不是每次写前才读影子状态；同时保持默认行为不变
（`docs/architecture.md` §4.2：≤200 点时拉取式足够，>200 点再上后台轮询）。

**设计（建议，实施前确认）**

- `state/shadow.py`
  - `ChangeEvent`（frozen dataclass）：`key`、`previous`、`current`、`changed_at`。
  - `add_listener(cb) / remove_listener(cb)`；`update()` 后仅当 `value` 或 `quality` 变化才通知，避免刷新风暴。
- `policy/engine.py`
  - `watch_points() -> frozenset[PointKey]`：汇总所有 `InterlockRule.when` 引用的点。
- `state/poller.py`（新增）
  ```python
  class StatePoller:
      def __init__(self, gateway, points, interval_s, *, max_consecutive_errors=3): ...
      async def start(self) -> None: ...   # 创建后台 task
      async def stop(self) -> None: ...    # cancel + await，幂等
  ```
  - 每次 tick 按 `points` 逐点 `gateway.read()`；读失败由 gateway 记 `quality=error`，poller 不中断，
    连续失败超阈值打 warning（`logging`）。
  - 总线本身是串行的，poller 与前台写共用同一把 transport 锁；不额外排队。
- `config/runtime.yaml`（新增）
  ```yaml
  state_refresh:
    mode: pull          # pull（默认）| poll
    interval_s: 2.0
  audit:
    path: audit/audit.jsonl
    rotate_mb: 32
  ```
- `config.py`：`load_runtime_config()`；`build_runtime(..., runtime_config=...)`；`Runtime.start()`
  在 `gateway.refresh()` 之后按 mode 启动 poller；`stop()` 先停 poller 再关设备。
- `cli.py`：`--poll/--no-poll` 覆盖配置（现场排查用），`switchboard watch` 可选（显示事件流）。

| ID | 任务 | 测试 |
|---|---|---|
| M1.1 | ShadowState 监听器与变更事件 | 值变触发、质量变触发、相同值刷新不触发、移除监听器后不触发 |
| M1.2 | PolicyEngine.watch_points() | 多规则去重；无互锁时为空集；非法引用在装载期已由现有逻辑报错 |
| M1.3 | StatePoller | 按 interval 刷新；stop 后无残留 task；读失败不退出；连续失败计数 |
| M1.4 | Runtime 装配 | pull 模式行为与现在完全一致；poll 模式启动/停止顺序正确 |
| M1.5 | fail-closed 回归 | poller 读失败 → quality=error → 互锁仍 deny（有测试） |

**退出标准**：`mode: pull` 时全量测试与 selftest 与 M0 一致；`mode: poll` 下互锁测试在状态刷新后
能正确放行/拦截；`asyncio` 无 "Task was destroyed but it is pending" 警告。

**风险**：后台轮询与写操作抢总线。缓解：逐点低频、与前台共用锁、默认关闭；现场点数 >200 时再评估
批量读（按设备一次读连续区间）。

---

### M2 审计持久化（1.5 人日）

目标：审计从「内存里能看」变成「落盘可追溯」，且落盘失败不能悄悄吞掉。

**设计（建议）**

- `policy/audit.py`
  - `AuditSink` 协议：`write(record)`、`flush()`、`close()`。
  - `MemorySink`：现有 `deque(maxlen=2000)`。
  - `JsonlSink`：append-only；内部 `asyncio.Queue` + 后台 writer task，
    避免在事件循环里做阻塞文件 IO（CLAUDE.md 约束）；每条记录立即 `flush()`，
    后台 writer 只负责把已入队的行写盘，`stop()` 排空队列（5s 上限）。
  - `AuditLog`：同步写内存环形缓冲、异步入队文件；`record()` 返回 `bool`（是否成功入队）。
  - 队列满 / 写盘异常：置 `degraded=True`，暴露 `degraded_reason`，不阻塞硬件路径。
- `models.py`：`CommandReceipt` 增加 `audit_ok: bool = True`（默认值保证旧测试不破）。
- `gateway.py`：`_execute()` 记录审计后，若失败用 `model_copy(update={"audit_ok": False})` 标记回执；
  `SkillResult.summary` 追加「审计降级」提示，让模型和人都知道。
- 轮转：按大小（默认 32MB）切到 `audit-YYYYmmdd-HHMMSS-NNNN.jsonl`
  （补零序号保证文件名字典序 = 创建顺序）；Windows 上活动文件被其它进程占用、
  rename 失败时直接切新分片，读取端合并活动文件与全部分片。
- `cli.py`：`audit --tail N / --since ISO8601 / --json / --export PATH`；`--file` 可读历史文件。

| ID | 任务 | 测试 |
|---|---|---|
| M2.1 | AuditSink / MemorySink / JsonlSink | 单条 JSON 字段完整；追加不覆盖；重启后历史仍在 |
| M2.2 | 异步 writer 生命周期 | start/stop 排空队列；stop 幂等；无未 await 协程警告 |
| M2.3 | 降级语义 | 模拟磁盘错误：写入仍成功、回执 `audit_ok=False`、日志有错误；不抛给硬件路径 |
| M2.4 | 轮转 | 超过阈值生成新文件；旧文件不被改写 |
| M2.5 | CLI 查询 | `--tail/--since/--json` 输出与文件一致 |

**退出标准**：selftest 的「审计记录完整」仍通过；临时目录跑一次写→杀进程→重启，`--file` 能读到
上一条记录；`audit_ok=False` 路径有测试。

**风险**：审计写盘引入异步生命周期复杂度。缓解：先做同步 append + `flush()`（实现最简单），
压测出现阻塞再切队列；计划默认按队列版实现，若两天内做不完降级为同步版并记录原因。

---

### M3 场景 Skill（1.5 人日）

目标：补上 `set_scene`，验证「一次意图 → 多条命令 → 整批判定 → 部分失败如实报告」这条路径。

**设计**

- `config/scenes.yaml`
  ```yaml
  scenes:
    away:
      label: 离家
      steps:
        - signal: living_light
          on: false
        - signal: main_dimmer
          percent: 0
        - signal: exhaust_fan
          on: false
  ```
- `skills/builtin/scene.py`：`SetSceneSkill(name="set_scene", risk=MEDIUM)`；
  只认信号名，经 `ctx.resolve()` 翻译；未知场景返回可用场景列表。
- 执行：全部步骤先解析成 `DeviceCommand`，一次 `gateway.write_many(commands, risk=MEDIUM)`，
  让策略看到 `batch_size`；部分失败按 `summarize_receipts()` 如实汇总（沿用现有 6/7 风格）。
- 语义保持 `docs/policy-spec.md` §待决 3：**尽力而为 + 如实报告，不回滚**。若整批被
  `max_points_per_command` 或 `require_confirm` 拦下，则一条都不执行。
- `list_devices` 输出追加场景清单（模型自查）。

| ID | 任务 | 测试 |
|---|---|---|
| M3.1 | 场景配置模型与装载期校验（未知信号/未知设备立即报错） | 非法场景在 build_runtime 阶段失败 |
| M3.2 | SetSceneSkill 命令组装 | 3 步场景 → 3 条命令，顺序保持 |
| M3.3 | 部分失败 | 中间一步被互锁拒绝：其余执行、summary 写明失败项与规则 id |
| M3.4 | 整批边界 | 超过 `max_points_per_command` 全拒；HIGH 风险触发 confirm |
| M3.5 | 回读不一致 | 场景内某点 verify_mismatch：`ok=False`，审计有记录 |

**退出标准**：新增场景测试 ≥5 条；selftest 增加一个场景环节（7→8）；模型目录里能看到场景名。

---

### M4 Agent 层硬化与确认回路（2 人日）

目标：把「循环能跑」变成「循环在坏输入、坏工具、坏模型下仍然可控」，并补上人工确认闭环。

| ID | 任务 | 说明 / 验收 |
|---|---|---|
| M4.1 | 脚本化 FakeLLM | 按预设返回工具调用/文本；测试多轮、连续工具调用、最终答复 |
| M4.2 | 错误回灌测试 | 未知工具、参数非法、Skill 业务失败、gateway 拒绝 → `is_error=True` 且模型能看到原因 |
| M4.3 | 并发与步数 | 同轮多工具串行（断言调用顺序）；`max_steps` 截断；不产生死循环 |
| M4.4 | 上下文质量 | 系统提示包含每个读数的 quality；stale 点必须显示 stale（构造 aged 快照） |
| M4.5 | 人工确认回路 | `confirm_pending` 时：CLI 打印操作摘要 + 确认提示；用户输入 y 后 `gateway.confirm(command, token)`；模型**不能**自行确认。测试：拒绝确认、token 过期、命令变更导致 token 失效 |
| M4.6 | 真模型冒烟 | `pip install -e ".[llm]"` + 设置 key；`chat` 完成「关客厅灯→读电表」两轮；记录为人工验收，不进 CI |

**退出标准**：`tests/` 中 Agent 层 ≥6 条；EchoLLM 离线模式可完整演示；真模型冒烟记录写入
`docs/harness-plan.md` 的验收表（日期、模型、结果）。

**风险**：确认交互与循环耦合。缓解：确认放在 `AgentSession`/CLI 层，Skill 与 gateway 不知道 UI；
token 校验仍在 `gateway.confirm()`。

---

### M5 HTTP 交互面（2 人日）

目标：让 harness 不止能 CLI 用，给现场/集成方一个稳定入口。

| ID | 任务 | 说明 |
|---|---|---|
| M5.1 | `server.py`（FastAPI） | `POST /api/chat`、`POST /api/estop`、`GET /api/state`、`GET /api/audit` |
| M5.2 | 鉴权 | Bearer token 从 `SWITCHBOARD_TOKEN` 读；未设置时只监听 127.0.0.1 并告警 |
| M5.3 | 急停旁路 | `/api/estop` 直接 `gateway.emergency_stop()`，不经过会话队列、不调模型 |
| M5.4 | 生命周期 | startup 连接 + 预热 + 启动 poller/audit writer；shutdown 逆序关闭 |
| M5.5 | 测试 | `httpx.ASGITransport` 覆盖四类端点；鉴权失败 401；estop 在模型不可用时仍成功 |

**退出标准**：`uvicorn switchboard.server:app` 本地起服务，curl 打通四端点；测试不依赖网络。

**风险**：新增 Web 依赖（fastapi/uvicorn）与「最小依赖」偏好冲突。缓解：放 `[http]` extra，CLI 用户不装。

---

### M6 现场联调与验收（3 人日，依赖硬件）

| ID | 任务 | 说明 |
|---|---|---|
| M6.1 | `word_order` 支持 | 档案级 `word_order: big|little`，int32/uint32/float32 解码与编码都覆盖；单测已落地，真机字序未核对 |
| M6.2 | 地址基准核对 | 明确档案 address 为 0-based 协议地址；用 `read --raw` / `hardware_check --expect-raw` 核对已知寄存器，不是靠猜 40001 偏移；现场核对待硬件 |
| M6.3 | RTU 真串口 | 单从站、多从站（同口不同 unit_id）、断线重连；记录帧间隔与超时参数 |
| M6.4 | TCP 真设备 | unit_id、timeout、retries、写后回读；记录一次 verify_mismatch 的现场现象 |
| M6.5 | 稳定性 | 8h 连续读写（含 poller），观察内存、task、审计文件大小与轮转 |
| M6.6 | 多主站冲突 | 若 PLC 也写同一批寄存器：先只读标记「不独占」，回读不一致时进告警而不是误判故障；最小方案（`exclusive_write` + `warning`）已实现，现场现象待记录 |
| M6.7 | 验收脚本 | `scripts/hardware_check.py` 已实现：连设备→读点→写一个安全点→回读→急停，输出报告；待真机运行 |

**退出标准**：一份现场验收记录（设备型号、地址、参数、结果、异常）；审计文件可导出并抽查 10 条
与操作日志对得上；急停物理按钮与 `switchboard stop` 均验证。

---

## 6. 测试矩阵

| 层级 | 必测用例 | 运行方式 |
|---|---|---|
| 模型/档案 | dtype 往返、量程越界、地址重叠、word_order | 单测 |
| policy | 四类规则正例/反例、短路顺序、fail-closed、`watch_points()` | 单测（`tests/test_policy_rules.py`、`tests/test_policy_watch_points.py`） |
| transport | 四区映射、位截断、寄存器掩码、异常码、读重试、写不重试、串口复用/冲突 | 假 client 单测 |
| transport 集成 | TCP 回环读写、越界读异常码 | 进程内 pymodbus server（不进 CI 或标记 integration） |
| gateway | 写后回读、verify_mismatch、互锁、频率、批量、confirm token、急停 | 单测 + selftest |
| state/poller | 变更事件、刷新周期、失败不中断、fail-closed | 单测（可控时钟/短间隔） |
| audit | JSONL 字段、追加、轮转、重启可读、落盘降级 | 单测 + 临时目录 |
| skills | 每个 Skill 正例/拒绝/回读不一致；场景部分失败 | 单测 |
| agent | 多轮、错误回灌、串行、max_steps、确认回路 | 脚本化 FakeLLM |
| HTTP | 四端点、鉴权、急停旁路 | ASGI 测试 |
| 全链路 | 自然语言 → 设备 → 回读 → 审计 | selftest（mock）+ 现场脚本 |
| 离线现场演练 | 真实 Modbus TCP 从站上的字序/写入/回读/急停/soak | `tests/test_sim_device.py`、`tests/test_field_rehearsal.py` |

**质量门（每个里程碑必跑）**

```
.venv/Scripts/python -m pytest -q
.venv/Scripts/python -m ruff check src tests
.venv/Scripts/python -m mypy src/switchboard
.venv/Scripts/switchboard.exe selftest
```

---

## 7. 风险登记

| 风险 | 影响 | 缓解 | 归属 |
|---|---|---|---|
| 后台轮询与写抢总线 | 写延迟、偶发超时 | 共用 transport 锁；默认 poll 1s（可切 pull）；逐点低频 | M1 |
| 审计异步生命周期泄漏 task | 退出卡住/丢最后几条 | stop 排空队列 + 超时；测试断言无 pending task | M2 |
| 落盘失败被静默吞掉 | 事故无法追溯 | 回执 `audit_ok=False` + 明显告警；不阻塞硬件 | M2 |
| 场景部分失败被模型说成全部成功 | 误判现场状态 | summary 强制「N/M + 失败项 + 规则」；测试覆盖 | M3 |
| 模型自行重试被拒操作 | 刷频率、反复撞互锁 | 系统提示 + loop 把拒绝作为 is_error；不自动重试 | M4 |
| 确认 token 被模型拿到并重放 | 绕过二次确认 | token 只在人工 UI 展示；工具结果里不含 token | M4 |
| HTTP 暴露被扫描 | 未授权操作 | 默认仅 127.0.0.1；Bearer token；estop 单独鉴权 | M5 |
| float32 字序反了 | 读数错一个数量级 | `word_order` + 现场已知值核对 | M6 |
| 多主站同时写 | 回读误报 verify_mismatch | 设备级 `exclusive_write` 标记：非独占时回读不一致降级为 `warning` 并进审计，不判设备故障、不做仲裁；现场现象待 M6.6 验证 | M6 |
| 无真机导致 M6 卡住 | 交付延期 | M1–M5 与硬件解耦；用回环 + mock 先验收 | 计划层 |

---

## 8. 待决事项与建议默认值

| # | 问题 | 建议默认 | 何时定 |
|---|---|---|---|
| D1 | 确认 token 作用域（单次/单点/会话） | 单次、单点、120s | M4 前 |
| D2 | 影子状态刷新：拉取 vs 后台轮询 | 默认 poll 1s（`runtime.yaml` 可切 `pull`；pull 下写入/确认前会刷新陈旧或缺失的互锁条件点） | 已定 |
| D3 | 写失败重试语义 | 传输层只重试读；写不重放（已实现） | 已定 |
| D4 | 多主站冲突 | v1 只做「非独占」标记 + 告警，不做仲裁（最小方案已实现：`exclusive_write` + `CommandReceipt.warning` + 审计 `warning`） | 已定（M6.6 离线部分） |
| D5 | 场景失败是否回滚 | 不回滚，如实报告部分成功 | M3 前 |
| D6 | 审计 fsync 频率 | 每条写入后台 `flush()`；进程崩溃可能丢队列中尚未落盘的记录，`stop()` 排空队列（5s 上限） | 已定 |
| D7 | 策略热更新 | 已实现（v2 提前）：`POST /api/policy/reload` 在运行中的服务内装载/校验并原子替换；坏配置返回 400、旧策略继续生效；CLI `policy check` 用于重载前自检 | 已定 |
| D8 | HTTP 鉴权形态 | Bearer token + 默认 localhost | M5 前 |
| D9 | ShadowState 变更监听器（M1.1） | 已实现（第三版 C9）：监听器只在值/质量变化时通知，`ShadowBroadcaster` 分发给 `GET /api/events` 的 SSE 订阅者；每个订阅者有界队列，慢客户端丢最旧事件。WebSocket 未做，SSE 足够当前单页消费 | 已定 |

---

## 9. 交付物清单

| 里程碑 | 代码 | 文档/证据 |
|---|---|---|
| M0 | `scripts/check.py`、类型修复 | 提交记录、一次全绿输出 |
| M1 | `state/poller.py`、`shadow` 订阅、`runtime.yaml` | poll 模式测试输出、无 task 警告 |
| M2 | `audit.py` sink、`audit_ok` 字段、CLI 查询 | 样例 JSONL、重启可读记录、降级测试 |
| M3 | `scene.py`、`scenes.yaml` | 场景测试、selftest 8/8 |
| M4 | 测试用 FakeLLM、确认回路 | agent 测试清单、真模型冒烟记录 |
| M5 | `server.py`、`[http]` extra | curl 记录、ASGI 测试 |
| M6 | `word_order`、`exclusive_write` 告警、`read --raw`、现场工具与 P1/P2 模拟 | 离线：`tests/test_word_order.py`、`tests/test_gateway.py` 非独占/急停用例、`tests/test_server.py` mock seed 字序回归、`tests/test_hardware_check.py` 5 项、`word_order_probe.py` 6 项、`tests/test_p1_simulation.py` 6 项、`tests/test_p1_rtu_simulation.py` 3 项、`tests/test_p2_drills.py` 3 项、selftest 8/8；现场：验收表、8h 稳定性记录（待硬件，未完成） |

---

## 10. 排期建议

| 周 | 内容 | 备注 |
|---|---|---|
| 第 1 周 | M0、M1、M2 | 全部可离线完成，每 2 天一次质量门 |
| 第 2 周 | M3、M4 | M4 的真模型冒烟需要 key，可放周末 |
| 第 3 周 | M5、M6.1–M6.2 | HTTP 与档案增强 |
| 硬件到位后 | M6.3–M6.7 | 预留返工时间；先 RTU 单从站，再多从站 |

每周结束更新本文档的「当前基线」表与证据；未完成的项顺延而不是压缩测试。

---

## 11. 变更控制

- 改动分层结构、写入口或安全不变量：先改 `README.md` 的设计立场，再改本文档。
- 新增 Skill / 规则类型：更新 `docs/skill-spec.md` 或 `docs/policy-spec.md` 的清单与测试矩阵。
- 任何「待决」项做出决定：从 §8 移到对应里程碑，并记录决定理由与影响面。
- 本计划与代码冲突时，以代码的实测行为为准，先修文档再继续排期。
