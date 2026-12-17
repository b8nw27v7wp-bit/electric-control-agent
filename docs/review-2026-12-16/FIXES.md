# 全量审查修复记录（2026-12-16 / 收口 2026-12-17）

对应 [README.md](README.md) 的 106 项发现（10 High / 42 Medium / 54 Low）。
修复由 7 个按文件归属并行的子代理完成，随后在 2026-12-17 收口跨文件遗留项：
服务端 `extra_headers` 合并语义 + 前端 `null` 删除、CLI `ValidationError` 兜底、
`switchboard stop` 使用 `include_scheduler=False`、`hardware_check` 回执 token 脱敏。

最终回归：`uv run python -m pytest -q` = **799 passed, 1 skipped**；
`uv run ruff check src tests scripts`、`uv run mypy src` 全绿；
前端 `npx vitest run` = 99 passed（16 文件），`npm run build` 通过并同步
`src/switchboard/web/`；`uv run python scripts/check.py` 全项 PASS。

新增/更新的回归测试：
- `tests/test_fix_2026_12_16_core.py`（29）
- `tests/test_fix_2026_12_16_devices.py`（28）
- `tests/test_fix_2026_12_16_server.py`（29，含收口 2 项）
- `tests/test_fix_2026_12_16_cli_skills.py`（38，含收口 3 项）
- `tests/test_fix_2026_12_16_sched_agent.py`
- `tests/test_fix_2026_12_16_history_scripts.py`（35）
- `frontend/tests/fix20261216.test.ts`（含收口 1 项）
- 既有测试最小更新：`tests/test_review_high_core.py`、`tests/test_review_fixes.py`、
  `tests/test_review_medium_server_skills.py`、`frontend/tests/grouping.test.ts`、
  `frontend/tests/reviewTelemetry.test.ts`。

---

## 1. 核心安全（part-1-core.md，19 项）

| # | 严重度 | 发现 | 主要文件 | 状态 / 修复与测试 |
|---|---|---|---|---|
| 1 | High | 急停先置闩锁再解析设备，单个未知 id 中止整次急停 | `gateway.py`, `skills/builtin/emergency.py` | 已修复：未知设备生成 REJECTED 回执并继续其他设备；空目标记 `estop_no_targets`；Skill 侧前置校验 |
| 2 | High | 批命令只按批前快照判定一次，可违反互锁 | `gateway.py` | 已修复：`_run_batch` 后续命令按最新影子/状态/授权逐条复核，失败 `batch_recheck` |
| 3 | High | 被拒 `confirm()` 回执泄漏新确认 token | `gateway.py` | 已修复：复核 CONFIRM 判定剥离 `confirm_token` |
| 4 | High | 调度器关闭或存储失败时跨进程闩锁/授权作废缺失 | `config.py`, `settings.py` | 已修复：`estop_state` 独立于调度器配置，失败高可见日志；显式注入设置保持隔离 |
| 5 | Medium | 急停每点重试连接且非 TransportError 中止整批 | `gateway.py` | 已修复：每设备仅连接一次、宽异常转 FAILED 回执 |
| 6 | Medium | 急停命令构造失败/未知目标静默跳过 | `gateway.py` | 已修复：逐点 FAILED 回执 + 审计 |
| 7 | Medium | 负值模拟量急停默认值 0 越界 | `gateway.py`, `devices/profile.py` | 已修复：按编码/量程选择合法回退值，找不到则 FAILED 回执；档案装载校验隐式默认值 |
| 8 | Medium | `unverified` 写失败留下批前 GOOD 旧读数 | `gateway.py` | 已修复：超时/回读失败/`--no-verify` 将影子读数标 STALE |
| 9 | Medium | 急停钩子失败后旧授权仍可用 | `gateway.py` | 已修复：`_grants_must_reapprove` 阻塞，`reset_estop()` 重试钩子成功才清除 |
| 10 | Medium | 事件循环上同步 SQLite（急停/快照/授权/装配） | `gateway.py`, `estop_state.py`, `config.py`, `scheduling/store.py`, `server.py` | 已修复：闸锁/共享状态/授权校验/审批与停止走 `asyncio.to_thread`，钩子与连接超时收紧；`stop` 跳过调度库同步初始化 |
| 11 | Medium | 无界整数在策略求值溢出 / `DeviceCommand` 宽松类型 | `models.py`, `policy/engine.py`, `cli.py` | 已修复：构造期与策略求值 fail-closed；CLI 解析按 dtype 归一化并兜底 `ValidationError` |
| 12 | Low | `RuntimeSettings` 缺 `extra="forbid"`/有限数校验 | `settings.py` | 已修复 |
| 13 | Low | `reset_estop()` 与执行中急停批次未串行 | `gateway.py` | 已修复：批次执行中拒绝复位 |
| 14 | Low | 已用 token 清理依赖墙钟 | `gateway.py` | 已修复：改单调时钟截止 |
| 15 | Low | `DeviceCommand` 宽松联合强转字符串/布尔 | `models.py` | 已修复：`mode="before"` 拒绝字符串/字节 |
| 16 | Low | 策略热更新可被旧快照覆盖 | `config.py` | 已修复：重载序号 + 摘要 + 应用锁，过期快照不生效并审计 |
| 17 | Low | `fingerprint()` 分隔符碰撞 | `models.py` | 已修复：改 JSON 数组编码 |
| 18 | Low | `SqliteEstopState` 缺行按未急停（fail-open） | `estop_state.py` | 已修复：缺行抛错，网关按已急停处理 |
| 19 | Low | `Runtime.start()` 失败/取消泄漏资源 | `config.py` | 已修复：异常前回滚已启动组件 |

## 2. 策略引擎与审计（part-2-policy.md，7 项）

| # | 严重度 | 发现 | 主要文件 | 状态 / 修复与测试 |
|---|---|---|---|---|
| 1 | High | 重叠确认规则导致操作永久无法确认 | `policy/engine.py`, `gateway.py` | 已修复：token 绑定命中的全部规则 id，复核跳过全部已确认规则，新增规则仍拒绝 |
| 2 | Medium | 审计 JSONL 含 U+2028/U+2029/NEL 被 `splitlines()` 截断 | `policy/audit.py` | 已修复：按 `\n` 切分，写出转义行分隔符，兼容读取旧记录 |
| 3 | Medium | 超大整数命令在策略求值抛 `OverflowError` | `policy/engine.py`, `models.py` | 已修复：捕获 OverflowError fail-closed，`InterlockCondition` 覆盖 |
| 4 | Low | 分片模式保留分片数 `keep+1` | `policy/audit.py` | 已修复：按文件名排序并计入活动文件 |
| 5 | Low | `stop()` 后/期间写入报 `audit_ok=True` 却未落盘 | `policy/audit.py` | 已修复：`_stopped` 标记拒绝并降级 |
| 6 | Low | 亚秒 `confirm_ttl_s` 被向上取整到整秒 | `policy/engine.py` | 已修复：微秒级过期时间 |
| 7 | Low | 急停默认回退 0 可能违反量程/编码 | `devices/profile.py`, `gateway.py` | 已修复（同 part-1 #7） |

## 3. 设备 / 传输 / 状态（part-3-devices.md，8 项）

| # | 严重度 | 发现 | 主要文件 | 状态 / 修复与测试 |
|---|---|---|---|---|
| 1 | High | 真实 pymodbus 写超时映射为 `TransportUnavailable` → FAILED 且绕过 `min_interval` | `transport/_modbus.py` | 已修复：超时/无响应映射为 `TransportTimeout` |
| 2 | Medium | Poller 退避用旧时钟且离线设备每点仍尝试 | `state/poller.py` | 已修复：链路失败跳过该设备其余点，跳过与截止时间用新鲜时钟 |
| 3 | Medium | 读重试持锁 sleep 阻塞写/急停与共享 RTU 总线 | `transport/_modbus.py`, `transport/modbus_rtu.py` | 已修复：每次尝试单独加锁，退避 sleep 在锁外 |
| 4 | Medium | 指数退避溢出（~1000 次失败后） | `state/poller.py` | 已修复：指数封顶，长失败序列保持记账 |
| 5 | Low | `parse_duration` 大写单位 KeyError / 巨大整数 OverflowError | `devices/profile.py` | 已修复：统一转 `ValueError` |
| 6 | Low | 隐式急停安全值 0 未做可表示性装载校验 | `devices/profile.py` | 已修复：显式校验范围与编码 |
| 7 | Low | `TransportConfig.timeout_s` 接受 `inf` | `transport/base.py` | 已修复：有限数校验 |
| 8 | Low | `connect_all()` 不捕获 RTU 重连 `ProfileError` | `devices/registry.py` | 已修复：逐设备捕获并继续 |

## 4. HTTP 服务（part-4-server.md，13 项）

| # | 严重度 | 发现 | 主要文件 | 状态 / 修复与测试 |
|---|---|---|---|---|
| 1 | High | 设置校验错误回显已存 `extra_headers`/`api_keys` 明文 | `settings.py`, `server.py` | 已修复：`format_validation_error()` 不序列化 input；server 错误详情二次脱敏；补 PUT/DELETE/probe 回归 |
| 2 | Medium | 探测沿用已存密钥可被 draft `kind` 变更/`base_url: null` 绕过同源 | `server.py` | 已修复：按有效目的地比较，非法 `base_url` 直接拒绝 |
| 3 | Medium | `session_for()` TOCTOU 产生重复会话状态 | `server.py` | 已修复：创建/恢复/切换串行化，等待退役完成 |
| 4 | Medium | 驱逐/改配置在等待会话锁前关闭会话 | `server.py` | 已修复：同步 `inflight` 计数，有等待者不关闭 |
| 5 | Medium | 删除历史会话（含 SQL delete）复活在途对话 | `server.py` | 已修复：先标记 `deleted`，写回补偿 |
| 6 | Medium | 并发 `/api/estop` 过早恢复 poller | `server.py` | 已修复：暂停引用计数 |
| 7 | Medium | 急停路径在事件循环同步写 SQLite | `gateway.py`, `estop_state.py`, `scheduling/store.py`, `server.py` | 已修复：线程化写入 + 超时收紧；`/api/estop`/`/api/resume`/`/api/health` 等读也下放线程 |
| 8 | Medium | 审批与急停检查-再执行竞态 | `scheduling/store.py`, `server.py`, `cli.py` | 已修复：事务内读共享代次/拒绝已急停；审批后复核并撤销；CLI 复核退出 1 |
| 9 | Medium | lifespan 启动失败或清理项抛错跳过清理 | `server.py` | 已修复：`AsyncExitStack` + 逐项隔离的清理 |
| 10 | Low | `/api/chat` 返回内部异常文本并写入历史 | `server.py` | 已修复：日志记录，响应/历史只给固定文案 |
| 11 | Low | 畸形 `Origin`/草稿 `base_url` 触发 500 | `server.py` | 已修复：解析异常统一拒绝/返回 `ok:false` |
| 12 | Low | `testserver` 永久在生产 Host 白名单 | `server.py` | 已修复：仅在 TestClient 合成 client host 下放行；既有测试改用 `127.0.0.1` |
| 13 | Low | 请求模型允许未知字段/无界字符串 | `server.py` | 已修复：`extra="forbid"` + 长度/数量上限（含 `extra_headers`） |

**收口补充**：掩码 `extra_headers` 的合并语义（part-8 高严重度配套）已实现：
`ProviderEditRequest.extra_headers` 支持 `str | None`，PUT 与 probe 共用 `_merge_extra_headers`
（缺省键保留、`***` 不落盘、`null` 删除、其余覆盖）；对应
`test_provider_headers_patch_merges_and_deletes_instead_of_replacing`、
`test_probe_draft_merges_masked_headers_with_stored_values`。

## 5. CLI 与 Skill（part-5-cli-skills.md，16 项）

| # | 严重度 | 发现 | 主要文件 | 状态 / 修复与测试 |
|---|---|---|---|---|
| 1 | Medium | `stop --device <未知>` 先置位闩锁/作废授权再报错 | `cli.py`, `skills/builtin/emergency.py` | 已修复：`start()` 前校验设备与可写急停点，退出 2 |
| 2 | Medium | `set --dry-run` 与真实写看到不同目标点质量 | `cli.py` | 已修复：预演前读目标点；参数校验前移到连接前 |
| 3 | Medium | `policy check` 缺 `policy.yaml` 时 0 规则通过 | `cli.py` | 已修复：缺文件/坏场景返回 2，自检全部配置 |
| 4 | Medium | 场景 `percent` 绕过单位/量程校验 | `skills/builtin/_helpers.py`, `scene.py` | 已修复：共用 `percent_to_engineering` |
| 5 | Medium | `create_schedule(set_level)` 保存必败任务 | `skills/builtin/schedule.py` | 已修复：创建时校验 `%` 单位与量程 |
| 6 | Medium | `schedule approve` 跨库急停检查-再执行竞态 | `scheduling/store.py`, `cli.py`, `server.py` | 已修复：store 事务原子检查 + CLI/HTTP 双重复核撤销 |
| 7 | Medium | `schedule approve/cancel` 忽略审计降级仍退出 0 | `cli.py` | 已修复：检查写入结果与 `audit.degraded`，降级退出 1 |
| 8 | Medium | Skill `async run()` 直接阻塞 SQLite | `skills/builtin/history_data.py`, `schedule.py` | 已修复：`asyncio.to_thread` 下放 |
| 9 | Low | 下次执行时间按 UTC 展示却声明 `Asia/Shanghai` | `skills/builtin/schedule.py`, `cli.py` | 已修复：按任务时区转本地 ISO 时间 |
| 10 | Low | `query_history` 的 `hours` 对 `sessions`/`session` 无效 | `skills/builtin/history_data.py` | 已修复：按 `updated_at`/消息 `ts` 过滤 |
| 11 | Low | Skill 参数非严格强转布尔/字符串 | `skills/builtin/*.py` | 已修复：共用 `StrictNumber/OptionalStrictNumber/StrictInteger/StrictBool` |
| 12 | Low | `--no-verify` 暴露给所有子命令但被忽略 | `cli.py` | 已修复：仅 `set`/`chat` 接受，其余 argparse 拒绝 |
| 13 | Low | CLI 连接/预热后才校验，异常路径不 `stop()` | `cli.py` | 已修复：先校验后连接，路径统一 `try/finally` |
| 14 | Low | `set --confirm` 对 `50`/`50.0` 指纹不同 | `cli.py`, `models.py` | 已修复：按 dtype 归一化数值；指纹 JSON 编码 |
| 15 | Low | `EmergencyStopSkill` 未知设备抛异常/actor 硬编码 | `skills/builtin/emergency.py` | 已修复：失败结果而非异常，透传 `ctx.actor` |
| 16 | Low | CLI `schedule` 未捕获 SQLite 错误出现 traceback | `cli.py` | 已修复：捕获 `sqlite3.Error`/`OSError` 输出可读错误退出 1 |

**收口补充 / 延后**：
- CLI `main()` 新增捕获 pydantic `ValidationError` → “配置错误”退出 2
  （`test_cli_main_turns_validation_error_into_config_exit` 同口径见
  `tests/test_fix_2026_12_16_cli_skills.py`）。
- `switchboard stop` 改为 `build_runtime(..., include_scheduler=False)`：急停前不再同步初始化
  `ScheduleStore`（共享急停代次仍会作废旧任务授权）。测试：
  `test_cli_stop_builds_runtime_without_scheduler`、
  `test_build_runtime_include_scheduler_false_skips_store_creation`。

## 6. 智能体 / 天气 / 定时任务（part-6-agent-scheduling.md，14 项）

| # | 严重度 | 发现 | 主要文件 | 状态 / 修复与测试 |
|---|---|---|---|---|
| 1 | High | `finish_run` 覆盖 `REVOKED`/`EXPIRED`，复活已取消任务 | `scheduling/store.py` | 已修复：仅 `approval_status='approved'` 才转 `NEEDS_REAPPROVAL` |
| 2 | Medium | 急停授权作废依赖可能失败的钩子 + 第二计数器 | `scheduling/store.py`, `gateway.py` | 已修复：授权校验同时要求共享急停代次，钩子失败置重批标记 |
| 3 | Medium | 急停同步等待 SQLite 后才下发硬件 | `scheduling/store.py`, `gateway.py` | 已修复：钩子/闩锁线程化并并发执行，钩子连接/忙等待超时缩短 |
| 4 | Medium | 忽略 `stop_reason == "max_tokens"` 返回截断文本/派发截断工具调用 | `agent/loop.py` | 已修复：短路返回截断提示并修复悬空 tool_use |
| 5 | Medium | OpenAI 适配器合成的 tool_call id 与存储消息不一致 | `agent/openai_compat.py`, `agent/loop.py` | 已修复：存储与 ToolCall 统一 id 归一化 |
| 6 | Medium | 授权校验在事件循环同步 SQLite | `gateway.py`, `scheduling/runner.py` | 已修复：异步路径 `to_thread`，runner 探测/认领下放线程 |
| 7 | Medium | 单条损坏任务行毒化 `claim_due_tasks` | `scheduling/store.py`, `runner.py` | 已修复：损坏行隔离禁用并记 FAILED，其余任务继续 |
| 8 | Low | OpenAI 适配器丢弃纯文本 assistant 消息 | `agent/openai_compat.py` | 已修复：保留字符串内容 |
| 9 | Low | Runner 把不可读急停状态当急停并永久撤销全部授权 | `scheduling/runner.py` | 已修复：不可读时跳过本轮且不撤销；已确认急停才撤销 |
| 10 | Low | Cron 单值步进 `5/15` 语义错误 | `scheduling/cron.py` | 已修复：按 Vixie 语义从起点到上限步进 |
| 11 | Low | 天气 `cache_ttl_s > max_age_s` 绕过上限 | `weather/config.py`, `weather/service.py` | 已修复：模型校验 + 运行期裁剪 |
| 12 | Low | 上下文超限恢复只识别英文短语 | `agent/session.py` | 已修复：补充 Qwen/DashScope/中文等提示词 |
| 13 | Low | 审批与急停竞态；审批后急停仍可存活 | `scheduling/store.py`, `server.py`, `cli.py` | 已修复（同 part-4 #8 / part-5 #6） |
| 14 | Low | 取消任务不撤销批内剩余命令的授权 | `gateway.py` | 已修复：批内后续命令逐条重验授权，失败 `grant_revoked` |

**部分/说明**：`reset_estop()` 未额外批量调用 `require_reapproval_for_all`；旧授权由共享急停代次
在 `get_write_grant`/`claim_due_tasks` 处拒绝并标记重批，效果等价。

## 7. 历史库与运维脚本（part-7-history-scripts.md，20 项）

| # | 严重度 | 发现 | 主要文件 | 状态 / 修复与测试 |
|---|---|---|---|---|
| 1 | Medium | SQL 控制台禁用词漏掉 `VACUUM <schema> INTO` | `history.py` | 已修复：正则覆盖可选 schema/引号/换行 |
| 2 | Medium | BOM 前缀绕过 `PRAGMA writable_schema`/ATTACH 检查 | `history.py` | 已修复：可见 SQL 归一化去 BOM |
| 3 | Medium | 总功率点匹配不到 `power_monitor_power_total` 回退任意 kW 点 | `history.py` | 已修复：精确后缀优先、确定性求和 |
| 4 | Medium | `aggregate()` 电量 MAX−MIN 在累计量重置后高估 | `history.py` | 已修复：`LAG` 相邻正增量求和 |
| 5 | Medium | `validate_library` 构造完整 Runtime 改仓库运行期数据库 | `scripts/qa_suite.py` | 已修复：隔离设置关闭历史/审计/调度且强制 pull |
| 6 | Low | 引号标识符 `load_extension` 绕过正则 | `history.py` | 已修复：提取引号标识符文本检查 |
| 7 | Low | 回路累计用全局 `last_t` 与陈旧 `last_kw` | `history.py` | 已修复：各回路独立持久化 `last_t` 并按各自间隔判定 |
| 8 | Low | `telemetry_samples` 迁移非原子/孤儿旧表丢数据 | `history.py` | 已修复：显式事务 + 启动恢复孤儿旧表 |
| 9 | Low | `execute_sql` 批量 DDL 部分生效且无审计 | `history.py` | 已修复：显式事务整体回滚；拒绝事务控制语句 |
| 10 | Low | `PRAGMA synchronous=NORMAL` 仅初始化连接生效 | `history.py` | 已修复：所有新连接统一设置 |
| 11 | Low | 缺 npm/node_modules 时跳过纯 Python 的 frontend-sync 检查 | `scripts/check.py` | 已修复：frontend-sync 恒执行，仅构建/测试受 npm 门控 |
| 12 | Low | `sim_device --force --emit-config` 可能误删配置备份目录 | `scripts/sim_device.py` | 已修复：生成目录写入 `.sim-generated` 标记并要求标记 |
| 13 | Low | `field_rehearsal --write-every 0` 仍传 `--write-target` | `scripts/field_rehearsal.py` | 已修复：只读 soak 省略目标并校验非负有限值 |
| 14 | Low | `soak` 审计统计包含既有分片/记录 | `scripts/soak.py` | 已修复：开始前快照基线，仅统计新增数据 |
| 15 | Low | `soak` 要求写入但时长不足首周期仍判通过 | `scripts/soak.py` | 已修复：要求实际写入/生效 > 0 |
| 16 | Low | `hardware_check --device` 未限制 `--write` 目标设备 | `scripts/hardware_check.py` | 已修复：范围外写入直接检查失败并跳过全部写入 |
| 17 | Low | `hardware_check` warning 文案与失败语义矛盾 | `scripts/hardware_check.py` | 已修复：文案统一说明 warning 仅解释原因、verify_mismatch 仍判失败 |
| 18 | Low | `qa_suite` 对齐逻辑把多传被忽略字段的已执行调用判为未执行 | `scripts/qa_suite.py` | 已修复：对齐时忽略模型丢弃的额外字段 |
| 19 | Low | `qa_suite` 状态断言忽略读数质量 | `scripts/qa_suite.py` | 已修复：记录并断言 quality=good |
| 20 | Low | `field_rehearsal` 相对 `--config` 解析基准与子进程 cwd 不一致 | `scripts/field_rehearsal.py` | 已修复：入口统一 `resolve()` |

**收口补充**：`hardware_check` 输出/JSON 回执新增 `_receipt_payload`，仅
`CONFIRM_PENDING` 保留 `confirm_token`，其他状态一律剥离。

## 8. 前端（part-8-frontend.md，9 项）

| # | 严重度 | 发现 | 主要文件 | 状态 / 修复与测试 |
|---|---|---|---|---|
| 1 | High | 全局 20s `api()` 超时中断长 `/api/chat`/probe/场景请求 | `frontend/src/api.ts` 等 | 已修复：`ApiOptions.timeoutMs`，长操作无客户端超时/探测 60s；中断文案说明服务端可能已执行并刷新状态 |
| 2 | High | 设置表单回传 `***` 覆盖真实 `extra_headers` 凭据 | `frontend/src/settingsForm.ts`, `server.py` | 已修复：前端不回传 `***`，删除基线键发送 `null`；服务端合并保留已存敏感头 |
| 3 | Medium | SSE 半开静默流不触发轮询回退/重连 | `frontend/src/composables/useSwitchboard.ts` | 已修复：活性看门狗中止旧流、恢复 1s 轮询并重连 |
| 4 | Medium | 聚合热力图把 stale/error 显示为“无读数” | `frontend/src/components/AnalyticsSidebar.vue`, `HeatmapPanel.vue` | 已修复：保留成员质量并显示异常/失败 |
| 5 | Medium | `/api/state` 轮询整体覆盖可回退较新 SSE 状态 | `frontend/src/events.ts` | 已修复：`mergeStateSnapshot()` 按 `read_at` 合并 |
| 6 | Low | 未保存的新 provider 无法删除且卡片卡住 | `frontend/src/components/SettingsDialog.vue` | 已修复：本地移除占位项，不发 DELETE |
| 7 | Low | ChatPanel 历史选择失败后下拉停留错误值 | `frontend/src/components/ChatPanel.vue` | 已修复：失败时复位选择显示 |
| 8 | Low | DevicePanel 分组汇总无质量标注 | `frontend/src/grouping.ts`, `DevicePanel.vue` | 已修复：汇总新增陈旧计数并标注 |
| 9 | Low | `start()` await 期间 `stop()` 泄漏 `auditTimer` | `frontend/src/composables/useSwitchboard.ts` | 已修复：await 后检查 `running` 并重置定时器 |

---

## 遗留/未做

- 全部 106 项均有对应修改或等价兜底；无功能项被整体放弃。
- 现场验收项（真机/串口/8h/物理急停）不在本次审查范围，状态见 `CLAUDE.md`。
- 上述修复已提交在 `d3bd7bb`；2026-12-17 评估后的后续修复见 `CLAUDE.md` 对应条目（工作区未提交）。
