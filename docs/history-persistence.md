# 使用历史持久化（SQLite）

对话记录、累计用电、回路功率峰值都落在 `history/history.db`（SQLite），
Web 页面刷新或服务重启后自动接上；也可以在会话里让智能体查询、修改这些数据。
不改变任何设备控制路径。

## 开关与配置

```yaml
# config/runtime.yaml
history:
  enabled: true          # 由配置开关控制；随仓库发布的配置显式打开
  dir: history           # 相对路径以项目根（config/ 的上一级）为基准
  sample_interval_s: 5.0 # 后台采样间隔
  chat_keep: 100         # 保留的会话数，超出删除最久未更新的
  retention_days: 30     # 采样保留天数（按天清理）
```

`history/` 已 gitignore。历史库打不开时 `build_runtime` 只记 warning 并把历史
降级为关闭（`Runtime.history = None`），**不会**影响 `switchboard stop`、对话或
设备操作；接口返回 `enabled: false`。运行期的读写失败同样只影响历史功能。

## 数据库

`history/history.db`，WAL 模式，每次操作独立连接（可在 `asyncio.to_thread` 中安全执行）。

| 表 | 内容 |
|---|---|
| `chat_sessions` | 会话：`session_id`、标题、时间、provider/model、`transcript`（JSON，仅用于恢复上下文） |
| `chat_messages` | 展示消息：`role`（user/assistant/error）、`text`、`ts`；按会话级联删除 |
| `telemetry_samples` | 采样：epoch 毫秒、总功率、电压、电流、累计电量、`circuits`（kW 点 JSON） |
| `telemetry_totals` | 单行累计：总累计电量、峰值/峰值时间、上次读数、各功率点累计 |
| `history_events` | 对历史数据的修改记录：时间、actor、动作、目标 |

历史数据的修改与设备审计分开：它不是硬件操作，不能进 `CommandGateway` 的
审计语义。

## 对话接续

1. 每轮 `/api/chat` 结束后，服务端追加 user / assistant（或 error）两条展示消息，
   并整体替换该会话的 `transcript` 快照。
2. 页面启动时读 `/api/history/sessions`，自动打开最近一段会话；
   `GET /api/history/sessions/{id}` 返回展示消息。
3. 下一条消息带着原 `session_id` 发给 `/api/chat`：进程内没有该会话时，
   服务端从数据库恢复 `transcript` 与 `session_id`，模型上下文因此是连续的。
4. 记录的 provider 被删除时退回默认 provider（模型沿用记录值）；
   完全没配置 provider 时按原逻辑返回 400。
5. `reset` 请求会清空存档里的 `transcript`，但展示消息保留。

历史里不含待确认 token。急停、确认、场景按钮这类不经 `/api/chat` 的页面消息
只存在于当前页面，不写入对话记录。

## 在会话里查改数据

智能体有两个只碰历史库、不碰设备的技能：

| 技能 | 能力 |
|---|---|
| `query_history` | `sessions` 最近会话；`session` 某段会话的消息；`energy` 用电/峰值/各回路累计；`energy_series` 最近采样序列。支持 `hours` 时间窗与 `limit`。 |
| `update_history` | `rename_session` 改标题；`delete_session` 删除整段会话。删除必须由用户明确同意后带 `confirm=true`，否则技能拒绝执行并提示模型先确认。 |

技能拿到的是收窄后的 `HistoryCatalog`，不是 `HistoryStore`：可以查询、改标题、
删其它会话，但**没有**原始数据库连接、任意 SQL 或采样写入入口。这与设备的
`DeviceCatalog` 是同一条结构性约束。当前正在进行的会话不能由技能删除——
本轮结束时它会重新写入，删除会"复活"；要删请先新建会话或切换历史。
用电采样是测量数据，不提供修改；避免把估算值改成一个看起来更"正确"的数。

页面侧同名能力：对话栏的「历史」下拉可切换会话，「重命名」「删除」按钮直接
修改当前会话（删除前有浏览器确认框）。

## SQL 控制台（人工）

在对话输入框输入 `/sql <语句>`，直接对 `history/history.db` 执行 SQL；结果以
`SQL` 消息展示，**不经过模型**，也不写入对话记录。

- 读语句（`SELECT` / `VALUES` / `EXPLAIN` / 只读 `PRAGMA`）立即执行；
  写语句（`INSERT` / `UPDATE` / `DELETE` / `CREATE` / `DROP` / `ALTER` /
  带赋值的 `PRAGMA` / `WITH` / 多条中含写）先返回"需要确认"，页面确认后带
  `confirm_write=true` 重试。未确认时服务端不执行任何语句。
- 拒绝 `ATTACH` / `DETACH` / `LOAD_EXTENSION` / `VACUUM INTO` /
  `PRAGMA writable_schema`：这些会跳出历史库或写出文件。字符串与注释里的
  同名文字不算。
- 单条结果最多 200 行（超出标记截断），整批执行超过 5 秒会被中止；
  BLOB 只报字节数，不回传内容。
- 只作用于历史库本身；不会碰设备、策略、配置或审计文件。
- 写语句执行成功后会记一条 `history_events`（actor=`web:sql`），并检查进程内
  会话是否还在库里：被 SQL 删掉的会话会一并丢弃，避免下一条消息把它写回来。
- 执行成功后会刷新历史下拉；当前对话面板里已显示的消息不会自动重载。
- 会话列表接口/页面默认最多展示 100 段（保留上限也是 100）；超过后需先用
  SQL 或 API 处理旧记录。

## 用电采样

- Web 服务启动后跑一个后台任务，每 `sample_interval_s` 从 `ShadowState` 取快照；
  只接受 `quality=good` 的数值。
- 记录：总功率、A 相电压、A 相电流、累计电量，以及全部 `unit: kW` 点
  （键为 `device.point`，即「回路功率」；现场有分回路 kW 点时自动纳入）。
- 累计规则与前端一致：`(P1 + P2) / 2 × Δt / 3600`；任一端缺读数，或间隔超过
  `max(4 × sample_interval_s, 30s)` 时不累加——断档期间宁可缺电量，不补算。
- 采样与累计在同一事务里提交，不会出现"采样进了、累计没进"的错位。
- 读取端只走时间索引，2 分钟窗口不会扫描全表。

## HTTP 接口

| 接口 | 说明 |
|---|---|
| `GET /api/history/sessions?limit=30` | 会话摘要（标题、时间、消息数、provider/model） |
| `GET /api/history/sessions/{id}` | 一段会话的展示消息；不存在返回 404 |
| `PATCH /api/history/sessions/{id}` | `{"title": "..."}` 重命名会话 |
| `DELETE /api/history/sessions/{id}` | 删除会话及其消息；同时丢弃进程内会话 |
| `POST /api/history/sql` | `{"sql": "...", "confirm_write": false}` 人工 SQL 控制台；写语句未确认时返回 `requires_confirmation` |
| `GET /api/history/telemetry?window_s=120` | 累计电量、峰值、各回路累计与最近采样（`t` 为 epoch 毫秒） |

`/api/health` 的 `history` 字段表示是否启用。

## 测试

`tests/test_history.py` 覆盖：SQLite 落盘/重载/裁剪/损坏库降级、非法 session id、
用电积分与断档、时间窗汇总、重命名/删除及事件记录、HTTP 会话恢复与增删改、
两个历史技能（含删除确认闸门与历史未启用时的降级）。
`frontend/tests/` 覆盖启动时自动接上最近会话、历史累计电量的合并与续算、
重命名/删除调用，以及 `/sql` 查询展示与写语句确认流程。
