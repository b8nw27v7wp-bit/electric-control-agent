# switchboard — 工程约定

电控智能体 harness。先读 `README.md` 的「设计立场」与 `docs/architecture.md`，再动代码。

## 不可违反的约束

1. **不新增旁路。** 任何写到硬件的能力都必须经过 `CommandGateway.write()`。
   如果你发现某处直接调 `Device.write_point()` 或 `Transport.write()`，那是 bug。
2. **Skill 不碰设备地址。** Skill 只认领域参数（`circuit`、`level`、`percent`），
   设备与点的映射由 `SkillContext` 注入的 `DeviceResolver` 完成。
3. **写后必回读。** 新增写路径时保留 `verify_readback=True` 语义，不要为了"快"关掉。
4. **急停路径不引入异步等待。** `emergency_stop()` 不得调用 LLM、不得弹确认、不得排队。
5. **状态带时间戳。** 任何返回给 LLM 的读数都要能追溯 `read_at` 与 `quality`。

## 代码风格

- Python 3.11+，`from __future__ import annotations` 一律写在文件头。
- 领域模型全部用 pydantic v2 `BaseModel`；不要用 dataclass 表达需要校验的东西。
- 异步统一 `async def`；不要在 `async` 函数里调用阻塞 IO。
- 公开接口写 docstring，说明**契约**（前置条件、异常、副作用），不要复述签名。
- 数值单位一律进字段名或 `unit` 字段（`temperature_c`、`power_kw`），不靠注释。

## 实现顺序

骨架里的 1–5 已全部落地；剩余为现场项（见 `docs/harness-plan.md` 的 M6）。
实现顺序保留作回顾：

1. `transport/modbus_tcp.py` → `transport/modbus_rtu.py`
2. `skills/builtin/*`
3. `agent/loop.py`
4. 策略互锁的状态订阅
5. 审计持久化

## M6 状态（2026-12-14）

已落地的离线项（有测试，不代表真机验证）：

- 档案级 `word_order: big|little`（默认 `big`，只影响 int32/uint32/float32；
  字内字节序始终 big）。
- 档案级 `exclusive_write`（默认 `true`）。`false` 时回读不一致仍返回
  `verify_mismatch`，但 `CommandReceipt.warning` 非空、审计记录带 `warning`、
  CLI 显示 `[告警]`；不做仲裁。
- 地址基准核对入口：`switchboard read DEVICE POINT --raw`；
  `scripts/hardware_check.py`（默认只读，`--expect-raw` / `--expect` / `--write` /
  `--estop` / `--json`；写入一律经 `CommandGateway`，没有跳过回读的开关）。
- 现场/交付工具：`scripts/word_order_probe.py`（字序判定）、`scripts/soak.py`
  （稳定性浸泡）、`scripts/archive_release.py`（带 SHA256 manifest 的归档）。
- 模拟证据：`tests/test_p1_simulation.py` 6 项（真实 pymodbus TCP）、
  `tests/test_p1_rtu_simulation.py` 3 项（假串口 client）、`tests/test_p2_drills.py` 3 项。
- `switchboard selftest` 9/9（含审计未降级）；`tests/` 799 passed + 1 skipped；
  pytest / ruff / mypy / 前端 99 项 / `scripts/check.py` 全绿。
- 审查收口（`coderevieproblem.md`）：gateway 全局写锁 + 急停代次/闩锁
  （急停后普通写入与旧确认 token 一律拒绝，`reset_estop()` 复位）；NaN/Inf 全链路
  fail-closed；整数位宽与 float32 回读容差；pull 模式写前刷新互锁条件点；
  策略引用装载期校验；HTTP Host/Origin 校验与回环也校验 token；审计 writer
  恢复与非 OSError 存活；未知设备/点返回回执；`--no-verify` 标 `unverified`。
- 写入语义收口（2026-12-08）：`gateway.confirm()` 按**最新**影子状态复核策略
  （互锁/设备状态/量程仍生效）；回读抛错时回执为 `unverified` 而非 `applied`；
  同一批次重复写同一个点返回 `rejected`/`duplicate_point`。
- 急停跳过设备状态拒绝（读数 error 也尽力下发），只保留静态与量程检查；
  覆盖全部可写输出：开关断开、模拟量写 `emergency_value`（默认 `min_value`/0），
  可用 `emergency_stop: false` 逐点排除。
- 运维语义：审计落盘失败后按退避自动重试并清除 `degraded`；确认 token 的跨进程
  密钥由 `SWITCHBOARD_CONFIRM_SECRET` 提供；CLI `set --risk` 可触发确认规则；
  Web 页面可携带 Bearer token；poller 对掉线设备按设备退避。
- 遗留项收口（2026-12-10）：陈旧判定与 `min_interval` 统一用单调时钟
  （`PointReading.read_mono` 不序列化；读失败保留上次 `read_at`/`read_mono`）；
  审计轮转在 Windows 跨进程占用时切新分片，读取端 `read_audit_log()` 合并
  活动文件与分片，`stop()` 超时后补写剩余队列；急停授权不再是 `DeviceCommand`
  字段（`PolicyContext.emergency` 只由 `emergency_stop()` 置位）；
  默认 `policy.yaml` 用水泵回路的 scoped `require_confirm` 让确认通道在
  agent 路径上可达。
- 测试用例与安全测试（2026-12-16）：`docs/test-cases.md`（按模块编号，含现场未覆盖项）、
  `docs/security-testing.md`、`tests/test_security.py`（23 函数 / 68 项）；
  pytest 当时 622 passed + 1 skipped（共 623 收集；当前口径见下方 2026-12-17），
  bandit `src` 0 告警/无噪声（误报已复核标注），
  pip-audit 运行时依赖 0 漏洞。加固：安全响应头（nosniff/X-Frame-Options/CSP 等，
  含 500/413 响应）、`/api/chat` 消息上限 16000 字符 + `extra=forbid` + provider/model 128、
  ASGI 请求体上限 1 MiB（413）、运行时 `assert` 改显式异常；
  `selftest` 关闭调度器与历史构造运行时，不残留共享急停闩锁、不撤销任务授权、不开生产历史库。
- Mock 初值预置与 `/api/mock/seed` 都按档案 `word_order` 编码。
- 策略热更新（第三版 C1）：`Runtime.reload_policy_async()` + `POST /api/policy/reload`；
  坏 YAML / 引用不存在的点返回 400，旧策略继续生效；文件缺失或重载后规则为空
  同样拒绝（不允许热更新把互锁/确认静默清空）；CLI `policy check` 做重载前自检。
- 写前预演（C2）：`CommandGateway.preview()` + `switchboard set --dry-run`；
  只读互锁条件点并给出 allow/deny/confirm，不写硬件、不写审计。
- 只读点表（C3）：`GET /api/devices` 返回 address/dtype/scale/量程/字序/独占写，
  Web 设备卡片可展开；不新增写路径。
- 确认复核收紧（C4）：`confirm()` 跳过签发 token 时命中的全部确认规则（token 绑定
  规则集合），其余规则仍须 ALLOW；策略热更新新增的确认规则会让旧 token 返回 `rejected`。
- 策略重载审计（C8）：`AuditRecord` 增加 `kind/event/event_data` 与
  `ReceiptStatus.EVENT`；成功记 `policy_reload`，失败记 `policy_reload_failed`，
  旧 JSONL 按 command 记录兼容读取。
- 实时推送（C9 / D9）：`ShadowState` 变更监听器只在值/质量变化时通知；
  `ShadowBroadcaster` + `GET /api/events`（SSE）推送 `snapshot`/`state`，
  慢订阅者丢最旧事件；前端 fetch 读流，断线回退 1s 轮询。
- M6 离线 TCP 演练（C10）：`scripts/sim_device.py` 按档案起真实 pymodbus TCP 从站
  （支持 `--fail-writes` / `--exception-code` / `--emit-config`）；
  `scripts/field_rehearsal.py` 串起字序、hardware_check、soak 并落证据。
  120s 演练通过，但真机/RTU/8h/物理急停仍未验收。
- 全量审查与并行修复（2026-12-16）：报告 `docs/review-2026-12-16/README.md`（8 分片 106 项：
  10 高 / 42 中 / 54 低），处理清单 `docs/review-2026-12-16/FIXES.md`；7 个并行修复分片 +
  跨文件收口（掩码 `extra_headers` 服务端合并/前端 null 删除、CLI `ValidationError` 兜底、
  `stop` 装配 `include_scheduler=False` 跳过急停前同步调度库）已落地。回归：
  `uv run python -m pytest -q` 799 passed + 1 skipped，`ruff`/`mypy` 全绿，
  前端 vitest 99 passed、`npm run build`/`scripts/check.py` 全通过。
- 全貌评估与按优先级修复（2026-12-17，工作区未提交）：急停闩锁合并保留
  "本地代次领先共享代次"的本地闩锁、并发急停计数、按设备并发下发；
  探测接口同源校验覆盖空 key/清除 key/改写 api_key_env；OpenAI 兼容适配器
  `finish_reason=length` 优先于 tool_use 且坏参数标记 `ToolCall.arguments_error`
  不再降级成空对象；`history.append_turn` 读失败不覆盖清空会话、遥测累计读取
  失败不写 0 覆盖；`/api/chat` 先会话锁后全局信号量、确认异常保留待确认项、
  过期 pending 清理、422 不回显提交值；CLI 批准复核急停代次；取消时保留已完成
  工具结果；`set_temperature` 定时任务创建期校验量程；`get_write_grant` 共享读取
  后复核；确认 token 绑定备用 reason 摘要（拒绝伪造「人工确认：」）；已用 token
  墙钟+单调双时钟清理；Mock 与真实 Modbus 共用读写请求校验；非 mock 拒绝
  `transport.initial`；`hardware_check` 拒绝非有限值；`word_order_probe` 在
  quality=error 时仍输出原始字与双字序诊断；前端增加访问 token 入口、场景按钮
  随 busy 禁用、ModalDialog 焦点陷阱/Esc/aria-labelledby。
  回归：pytest 879 passed + 1 skipped（共 880 收集）；ruff 与 `mypy src/switchboard`
  全绿；前端 vitest 18 文件 / 106 项、`npm run build` 通过。
- 低优先/存疑项收口（2026-12-17 续，并行子代理修复）：网关写/读/预读/回读/解析
  路径统一把业务异常收敛成回执或 ERROR 读数（BaseException 继续传播）；ShadowState
  容量淘汰跳过互锁条件点与档案登记点（动态读取，策略热更新新增条件点同样保护）；
  `AgentSession.send` 加会话内异步锁、超限裁剪只落在整轮/工具配对安全边界；
  Anthropic 与 OpenAI 兼容适配器对 429/5xx/超时/连接瞬时故障做有界指数退避重试
  （4xx 其它错误不重试，保留原文）；`schedule_runs` 与 `history_events` 增加
  按条数/天数留存清理，runner 每个任务使用各自真实开始/结束时刻；
  SSE 断连/取消立即注销订阅（`_ClosingStreamingResponse` + frames finally）；
  CLI `schedule` 全路径 `await rt.stop()` 并清掉恒 False 死变量；Resolver 拒绝
  重复信号名/别名等于自身名；前端 `useTelemetry` 暴露 stop 并在 App 卸载时调用、
  停止后不再写状态。

仍需现场或真实 key，不得写成已完成：

- M6.3 RTU 真实串口、M6.4 TCP 真设备、M6.5 8h 稳定性、M6.6 多主站现场现象。
- 物理急停按钮、现场验收记录签字、`v1.0.0` tag 与最终归档。
- M4.6 真模型冒烟已于 2026-12-14 用 DeepSeek 完成（CLI + HTTP 两轮），传输层仍为 Mock。

## 测试

- `tests/` 不连真实硬件：默认 Mock 传输层；TCP 用进程内 pymodbus 从站，
  RTU 用假串口 client。
- 每个策略规则至少一条正例、一条反例。
- 回读不一致的场景必须有测试（模拟写入成功但回读值未变）。
