# 全量代码审查报告（2026-12-16）

8 个并行审查分片覆盖 `src/switchboard/**`、`scripts/**`、`frontend/src/**`、`config/**` 与对应测试。
每条发现含文件行号、类别、置信度、证据、失败场景、修复建议与测试缺口，详情见各分片文件。

## 汇总

| 分片 | 范围 | 严重 | 高 | 中 | 低 | 文件 |
|---|---|---:|---:|---:|---:|---|
| 1 | 核心安全（gateway/estop/models/secrets/errors/config/settings） | 0 | 4 | 7 | 8 | [part-1-core.md](part-1-core.md) |
| 2 | 策略引擎与审计（policy/engine, policy/audit, policy.yaml） | 0 | 1 | 2 | 4 | [part-2-policy.md](part-2-policy.md) |
| 3 | 设备/传输/状态（devices, transport, state, 设备档案） | 0 | 1 | 3 | 4 | [part-3-devices.md](part-3-devices.md) |
| 4 | HTTP 服务（server.py） | 0 | 1 | 8 | 4 | [part-4-server.md](part-4-server.md) |
| 5 | CLI 与 Skill（cli.py, skills/**） | 0 | 0 | 8 | 8 | [part-5-cli-skills.md](part-5-cli-skills.md) |
| 6 | 智能体/天气/定时任务（agent, weather, scheduling） | 0 | 1 | 6 | 7 | [part-6-agent-scheduling.md](part-6-agent-scheduling.md) |
| 7 | 历史库与运维脚本（history.py, scripts/**） | 0 | 0 | 5 | 15 | [part-7-history-scripts.md](part-7-history-scripts.md) |
| 8 | 前端（frontend/src/**） | 0 | 2 | 3 | 4 | [part-8-frontend.md](part-8-frontend.md) |
| **合计** | | **0** | **10** | **42** | **54** | **106 项** |

## 高严重度问题（10）

1. **[core] 急停先置闩锁后解析目标设备**：一个未知设备 id 会让整次急停中止，其他设备得不到急停下发。
2. **[core] 批命令只按批前快照判定一次**：批内前序写入改变互锁条件点后，后续命令仍按旧快照放行，互锁可被违反。
3. **[core] 被拒的 `confirm()` 回执泄漏全新可执行确认 token**：结合策略热更新新增确认规则可绕过确认。
4. **[core] 调度器关闭或其状态库失败时，跨进程急停闩锁与任务授权作废静默缺失**。
5. **[policy] 重叠确认规则使操作永久无法确认**：首条命中规则签发 token，`confirm()` 复核又跳过不同规则，陷入无限确认/拒绝循环。
6. **[devices] pymodbus 写超时被映射为 `TransportUnavailable`**：网关把结果记为 `FAILED` 而非 `UNVERIFIED`，并绕过 `min_interval` 节流。
7. **[server] 设置校验错误在 HTTP 响应里回显已存储的 `extra_headers`（及可能 `api_keys`）敏感值**。
8. **[scheduling] `finish_run` 覆盖 `REVOKED`/`EXPIRED` 状态**：被取消/过期的任务被"复活"。
9. **[frontend] 全局 20s `api()` 超时会中断长时间 `/api/chat` / probe / 场景请求**：服务端可能已执行写入，前端却报失败。
10. **[frontend] 设置表单把掩码 `extra_headers` (`"***"`) 原样回传并在保存时覆盖真实凭据**。

## 中严重度主题（42）

- **核心安全**：急停重试连接与连接异常中止整批、构造不出急停命令时静默跳过、负值模拟量急停默认值 0 越界、未确认写后影子状态保留旧 GOOD 值、授权作废依赖可能失败的钩子、事件循环上的同步 SQLite、无界整数在策略求值溢出。
- **策略/审计**：审计 JSONL 因 U+2028/U+2029/NEL 被 `splitlines()` 截断丢失、超大整数触发 `OverflowError` 而非拒绝。
- **设备/传输/状态**：poller 退避用旧时钟且离线设备仍逐点尝试、读重试在持锁时 sleep 阻塞写与急停、指数退避溢出、写超时分类。
- **服务**：probe 同源校验可被 draft `kind` 变化绕过、`session_for()` TOCTOU 重复会话、驱逐/改配置先关会话再等锁、删除历史会话复活、并发 `/api/estop` 过早恢复 poller、急停同步 SQLite 阻塞事件循环、审批与急停竞态、lifespan 清理被跳过。
- **CLI/Skill**：`stop --device <未知>` 先置闩锁与作废授权再报错、`set --dry-run` 与真实写快照不一致、`policy check` 缺文件仍通过、场景 `percent` 绕过量程校验、`create_schedule` 可保存必然失败任务、`schedule approve` 与急停跨库竞态、审计降级仍返回 0、Skill 内同步 SQLite 阻塞事件循环。
- **智能体/调度**：急停授权作废依赖第二计数器、急停同步等待 SQLite、忽略 `stop_reason=max_tokens`、OpenAI 兼容层 tool_call id 不一致、授权校验同步 SQLite、单条损坏任务行毒化整轮 claim。
- **历史/脚本**：SQL 控制台漏掉 `VACUUM <schema> INTO`、BOM 绕过 `PRAGMA writable_schema` 检查、总功率点后缀匹配失败、累计量重置后用电量高估、`qa_suite.validate_library` 改写仓库运行期数据库。
- **前端**：SSE 半开连接无轮询回退/重连、聚合热力图把 stale/error 显示为"无读数"、`/api/state` 轮询整体覆盖设备状态可回退较新 SSE 事件。

## 低严重度主题（54）

见各分片文件。集中在：配置模型缺少 `extra="forbid"`/有限数校验、token 指纹与时钟边界、令牌命名空间、审计轮转/停机竞态、Skill 参数强转与 CLI 参数暴露、cron/天气配置边界、历史库迁移原子性、脚本参数与统计口径、前端表单与定时器清理等。

## 修复状态

全部 106 项已并行修复并收口跨文件遗留项，逐项记录见 [FIXES.md](FIXES.md)。
最终回归：Python 799 passed / 1 skipped，ruff / mypy 全绿，前端 99 passed，
`npm run build` 与 `scripts/check.py` 全通过。
