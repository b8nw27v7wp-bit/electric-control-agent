# switchboard 代码审查问题清单（P0–P3）

> 基线：`main @ cada1ad`（2026-12-09）
> 范围：`src/`、`scripts/`、`tests/`、`config/` 与文档约定
> 方法：6 个子代理分模块并行审查 + 主线逐条复核；关键结论用仓库 `.venv` 实测复现
> 质量门：`pytest` 200 passed；`ruff`、`mypy` 通过
> 未验证：真机 RTU/TCP（M6.3/M6.4）、真实模型（M4.6）、8h 浸泡（M6.5）

等级定义：

| 等级 | 含义 |
|---|---|
| P0 | 安全路径/数据损坏，必须优先修 |
| P1 | 正常使用会错的 bug，或安全不变量在特定配置/并发下失效 |
| P2 | 边界、健壮性、可观测性、测试有效性 |
| P3 | 次要问题、死代码、文档与体验 |

状态标记：`[新增]` 本次新发现；`[R1]`–`[R10]` 已在 `docs/completion-plan-2.md` 登记。`[实测]` 表示用 `.venv` 复现过，`[代码]` 表示由代码路径确认。

汇总：**P0 1 项、P1 9 项、P2 26 项、P3 25 项**。其中 R1–R10 已知项 8 项，其余为新增或补充。

---

## P0

### P0-1 急停与在途写批次无互斥，急停后仍可能重新合闸 `[新增][实测]`

**位置**：`src/switchboard/gateway.py:149-192`（`write_many`）、`src/switchboard/gateway.py:351`、`src/switchboard/server.py:295-315`（场景）、`src/switchboard/server.py:409-419`（急停）。`/api/scenes`、`/api/confirm` 与 `/api/estop` 都不在 `chat_lock` 内，gateway 也没有全局写锁。

**证据/复现**：用每次写 `await asyncio.sleep(0.01)` 的传输层模拟真实总线：

1. 启动急停批次（9 个可写点）；
2. 2ms 后启动一个已通过策略的场景批次（relay_1/3/5 合闸）；
3. 急停 9 条回执全部 `applied`，场景 3 条也全部 `applied`；
4. **最终线圈地址 0（relay_1）仍为 ON**。

原因：场景在急停首批写“在途”时完成判定（`_last_writes` 尚未落表），随后逐点执行；急停写 False 并回读成功后，场景的后续写入仍会落在急停之后。同一根因还让两个并发同点写同时通过 `min_interval`（实测两次写都放行），并让场景/确认批次按旧快照继续执行。

**影响**：操作员看到“急停已执行”，硬件上仍有回路带电。Web 上场景按钮与急停按钮可同时/连续点击，两个浏览器标签页也能触发。

**修复方向**：gateway 增加覆盖“判定→下发→回读”的全局写锁，并给急停加 epoch/停机闩锁：批次在每个点下发前检查 epoch，急停后中止旧批次并在复位前拒绝普通写。**只加锁不够**——若急停先拿到锁，普通批次仍会在其后执行。

---

## P1

### P1-1 NaN/Inf 读数被判 `quality=GOOD`，数值互锁 fail-open `[新增][实测]`

**位置**：`src/switchboard/devices/profile.py:271-277`（`out_of_range` 对 NaN 比较恒 False）、`src/switchboard/devices/device.py:60`、`src/switchboard/policy/engine.py:108-128`（`matches` 只对非 GOOD 的 quality fail-closed）。

**证据/复现**：float32 条件点读到 `nan`，quality 为 `good`；配置 `when: {point: cond, above: 1}` 的互锁后，目标点写入返回 `applied`（本应 fail-closed 拒绝）。`/api/state` 把 NaN 序列化为 `null` 但 quality 仍是 `good`；LLM 上下文显示 `nan [good]`。

**影响**：真实 float32 传感器常用 `0x7FC00000` 表示无效值；数值互锁（高于/低于某值则拒绝）会因 NaN 比较为 False 而放行，违背 `matches()` 注释声明的 fail-closed。`hardware_check` 的 `quality is GOOD` 检查也会误判通过。

**修复方向**：`decode`/`out_of_range` 把非有限值判为 `ERROR`；`matches()` 对非有限值返回 `True`；`check_range` 与 `DeviceCommand` 拒绝非有限值。

### P1-2 `state_refresh.mode=pull` 下互锁条件点永不刷新，数秒后永久锁死 `[新增][实测]`

**位置**：`src/switchboard/config.py:287-305`（仅 poll 模式创建 poller）、`src/switchboard/config.py:67-82`（只在启动时 refresh 一次）、`src/switchboard/policy/engine.py:108-128`。

**证据/复现**：切到文档支持的 `mode: pull`，启动后 2.3s 写 `relay_3` → 被 `IL-2` 拒绝（`main_breaker` 的 `stale_after: 2s` 已过期）。内置 `away` 场景包含 relay_3/relay_6，在该模式下必然失败。

**影响**：`pull` 是文档明确支持的选项；一旦选择，所有被互锁覆盖的点在启动 `stale_after` 后会被永久拒绝，且只有拒绝回执，没有日志/告警。

**修复方向**：写入/确认前按 `PolicyEngine.watch_points()` 刷新 stale 的条件点；或 pull 模式遇到 interlock 规则直接拒绝启动并报错。

### P1-3 整数 dtype 编码静默回绕，错误值已落在总线上 `[新增][实测]`

**位置**：`src/switchboard/devices/profile.py:242-258`（`& 0xFFFF` / `& 0xFFFFFFFF`）；`check_range`（`:261-269`）只看配置的 min/max，不看 dtype 位宽。

**证据/复现**：

| 写入 | encode 结果 | 设备侧解码 |
|---|---|---|
| uint16 70000 | `[4464]` | 4464 |
| int16 40000 | `[40000]` | -25536 |
| uint16 -1 | `[65535]` | 65535 |

**影响**：档案未配置（或配置得比 dtype 更宽）`min_value/max_value` 时，越界工程值会以完全不同的数值落到硬件。回读会报 `verify_mismatch`，但错误值已经下发且无回滚。与 `encode()`“越界抛 `ProfileError`、不产生总线流量”的契约直接矛盾。

**修复方向**：按 dtype 校验 `raw` 的可表示范围（int16/uint16/int32/uint32）；装载期校验 min/max 映射后的 raw 不越位宽。

### P1-4 float32 回读容差过大，产生假 `verified` `[新增][实测]`

**位置**：`src/switchboard/gateway.py:39-47`（`tolerance = max(|scale|*0.51, 1e-6)`），不区分 dtype。

**证据/复现**：float32、scale=1.0 的可写点，请求 21.0、设备实际 21.5 → 回执 `applied`、`verified=True`。

**影响**：float32 没有整数量化步长，0.51 的容差会把明显错误当成成功；scale 更大的浮点点更严重（容差 0.51×scale）。这直接削弱“写后必回读”的核心保证。

**修复方向**：把 dtype 传入比较；整型才用半个 LSB，浮点用相对/极小绝对容差或逐点可配置 epsilon。

### P1-5 `switchboard stop` 在急停前做全量状态预热，急停被拖慢 `[新增][代码]`

**位置**：`src/switchboard/cli.py:196-202`（`_prepare` → `rt.start()`）、`src/switchboard/config.py:67-82`（`connect_all` + `gateway.refresh`）、`src/switchboard/gateway.py:119-135`（串行读全部点，读失败按 retries 重试）。`scripts/hardware_check.py` 的 `--estop` 同样先走 `runtime.start()`。

**影响**：总线慢或有设备离线时，示例配置 13–17 个点 × 1s 超时 × 2 次尝试可让 `switchboard stop` 等数十秒才发出第一条断开命令。与 README/CLAUDE.md“急停不排队、确定性路径”冲突。

**修复方向**：给急停入口提供不预热影子状态的启动路径（急停策略本就跳过 device_state/interlock），或先下发急停再预热。

### P1-6 急停不作废已签发的待确认操作 `[新增][实测]`

**位置**：`src/switchboard/server.py:384-395`（pending 存入会话）、`src/switchboard/server.py:397-405`（确认）、`src/switchboard/server.py:409-419`（急停不清 pending）、`src/switchboard/gateway.py:194-258`（token 不绑急停代次）。

**证据/复现**：低阈值确认规则 → `confirm_pending`；急停（回执 `applied`，final=False）；0.6s 后点“确认” → `applied`，硬件 relay 重新为 1。`min_interval` 只能挡住急停后 500ms 内，挡不住人工点击。

**影响**：确认弹窗未关时点急停，再点“确认执行”，负载会被重新合闸。CLI 跨进程（同一 `SWITCHBOARD_CONFIRM_SECRET`）同样成立。

**修复方向**：急停清空所有会话 pending；token 载荷加入急停 epoch；`halted` 未复位前确认接口拒绝执行。

### P1-7 Web 急停提示无视回执状态 `[新增][代码]`

**位置**：`src/switchboard/web/app.js:513-523`。

**证据**：`toast('已急停：${result.count} 个回路断开')` 中 `result.count` 是目标数，不是成功数；`/api/estop` 即使每条回执都 `failed` 也返回 200。

**影响**：设备离线、总线异常时 UI 仍显示“已急停：N 个回路断开”，操作员误以为输出已断开。属于安全反馈错误。

**修复方向**：按 `receipts` 的 `status`/`ok` 统计成功与失败；失败必须显式红色提示并列出点位；没有一条 `applied` 时不能说“已执行”。

### P1-8 回环监听时 API 无 CSRF / DNS-rebinding 防护 `[新增][代码]`

**位置**：`src/switchboard/server.py:195-205`（回环绑定完全跳过鉴权）、`src/switchboard/server.py:295-315` / `:409-419`（无 body 的 POST）。没有 `Host` 白名单、`Origin`/`Sec-Fetch-Site` 校验。

**影响**：任意网页可用表单或 `fetch(no-cors)` 触发 `/api/estop` 与 `/api/scenes/{name}`；DNS rebinding 后可同源读取 `/api/state`、调用 `/api/chat`、`/api/confirm`、`/api/mock/*`。对电控系统属于未授权物理操作。即使配置了 token，回环绑定下中间件也不会校验它。

**修复方向**：`TrustedHostMiddleware` + 状态变更接口的 `Origin`/`Sec-Fetch-Site` 校验或 CSRF token；若配置了 token，回环也应校验，而不是按 bind 地址跳过。

### P1-9 策略规则引用的设备/点从不校验，安全规则会静默消失 `[新增][实测]`

**位置**：`src/switchboard/config.py:172-179`（`load_policy` 不接 registry）、`src/switchboard/policy/engine.py:68-71`（`applies`）、`:137-138`（`covers`，只做字符串比较）。`errors.py` 的 `PolicyConfigError` docstring 明确把“引用不存在的设备/点”列为职责。

**证据/复现**：`RangeRule` 的 `device` 拼成 `boardd`，写 5（本应被 min=10 拒绝）→ `applied`。

**影响**：设备/点改名或 policy.yaml 拼错时，`deny.device`/`deny.points` 拼错 → 互锁永远不命中（fail-open）；`when.device/point` 拼错 → 目标点被永久拒绝；range/min_interval/require_confirm 的 scope 拼错同样静默失效。

**修复方向**：装载期用 registry 校验每条规则的 `device`/`points`（interlock 的 `when` 与 `deny` 都要），不存在即抛 `PolicyConfigError`；`watch_points()` 接进 poller（同时解决 P1-2）。

---

## P2

### P2-1 NaN/Inf 写值穿透量程与编码，异常逃出 gateway `[新增][实测]`

- **位置**：`src/switchboard/devices/profile.py:239-259`、`src/switchboard/gateway.py:350-353`。
- **证据**：`check_range` 放行 NaN；uint16/int16 写 NaN 抛 `ValueError`、`inf` 抛 `OverflowError`；float32 写 NaN 编成 `[32704, 0]`、inf 编成 `[32640, 0]`。`_execute` 只捕获 `(TransportError, ProfileError)`，异常穿出 `gateway.write`，`write_many` 整批中断；CLI `_parse_value` 和 `/api/mock/seed` 都接受 `nan`/`inf`。
- **影响**：整数点在 CLI/HTTP 侧变成 traceback/500；float32 把 NaN/Inf 真正写进寄存器；同批次后续命令（场景、急停）不再执行。
- **修复**：`encode` 对非有限值和 float32 溢出抛 `ProfileError`；策略静态检查拒绝非有限值；`DeviceCommand` 加有限性校验；`_execute` 兜底捕获编码异常转 FAILED。

### P2-2 写超时记为 `failed` 且不记 `_last_writes`，重试可重复动作 `[新增][代码]`

- **位置**：`src/switchboard/gateway.py:350-356`、`src/switchboard/transport/_modbus.py:305-310`。
- **证据**：`await device.write_point()` 抛 `TransportError` 时直接 `_failed` 返回；`_last_writes` 只在成功后才更新。传输层自己说明写超时“链路可能只是没等到回应”，并拒绝重放。
- **影响**：写帧可能已下发，回执却是 FAILED；模型/运维看到 failed 后立刻重试会通过 `min_interval`，同一物理动作可能执行两次。
- **修复**：对“可能已下发”的写超时也记 `_last_writes`，状态用 `UNVERIFIED` 或明确“可能已生效”；与发送前失败/从站异常码区分。

### P2-3 未知设备/点抛 `ProfileError` 而非回执；deny/confirm 先读总线 `[新增][实测]`

- **位置**：`src/switchboard/gateway.py:299-311`（`_execute` 在 DENY 分支前 `registry.get` / `device.read_point`）。
- **证据**：`gateway.write(DeviceCommand(device_id="ghost", ...))` 抛 `ProfileError`；已知设备 + 未知点同样在预读时抛 `ProfileError`。policy 本会把它们判为 `static` DENY。deny/confirm 路径在 `prev_value is None` 时还会先读一次总线。
- **影响**：违背 `write()` docstring“返回回执，不抛业务异常”；`write_many` 中坏点排在后面时，前面的命令已真实下发并审计，但调用方拿不到回执，不知道哪些点已改；拒绝/待确认命令产生不必要的总线流量。
- **修复**：先判断 verdict 再访问设备；`_execute` 内捕获 `ProfileError` 构造 REJECTED 回执；预读失败不得穿透。

### P2-4 审计 `degraded` 在队列满后永不复位 `[新增][实测]`

- **位置**：`src/switchboard/policy/audit.py:250-261`（`write` 队列满 `_mark_degraded`）、`:270-292`（成功写盘只重置 `_delay`）、`:210-214`（`_clear_degraded` 只在 reopen 成功分支调用）。
- **证据**：把队列填满后 `write` 返回 False、`degraded=True`；writer 排空后（队列 726、文件 9274 行）`degraded` 仍为 True，下一次 `write` 仍返回 False。
- **影响**：慢盘或突发写满一次后，所有回执 `audit_ok=False`、detail 追加“审计降级”、Web 告警条常亮，直到进程重启或再发生一次写失败并 reopen 成功。
- **修复**：`_append` 成功后清除降级标记；把“队列满丢弃”与“写盘失败”分开记录；`_clear_degraded()` 放在“写成功后”。

### P2-5 审计 writer 遇非 OSError 静默死亡，状态仍报健康 `[新增][实测]`

- **位置**：`src/switchboard/policy/audit.py:263-268`（`_run` 无兜底）、`:270-292`（只 `except OSError`）、`:305-316`（`line.encode("utf-8")`）。
- **证据**：`reason` 含孤立代理字符 `\ud800` 时，writer 任务因 `UnicodeEncodeError` 死亡；`write()` 仍返回 True、`degraded=False`，第二条记录继续入队（队列只涨不落），`stop()` 重新抛 `UnicodeEncodeError`。
- **影响**：审计静默停止落盘，直到队列满（1 万条）才暴露；`Runtime.stop()` 还会抛异常。
- **修复**：`_run` 外层统一 `except Exception` → 标记降级、记录日志并重启 writer；编码使用 `errors="backslashreplace"`；`write()` 检查任务是否存活。

### P2-6 `--no-verify` 把未回读写入标成 `applied` 并伪造 GOOD 影子状态 `[R1][实测]`

- **位置**：`src/switchboard/cli.py:56-58`、`:196-202`、`src/switchboard/gateway.py:387-413`。
- **证据**：让 Mock 下一次写入不生效，`verify_readback=False` 时回执 `applied/ok=True`、硬件 relay_2=0，影子状态却是 `True/good`。`switchboard stop --no-verify` 也把未验证当成功。
- **影响**：无回读证据时报告成功、退出码 0；影子状态被伪造成请求值且时间戳是新的，后续互锁/策略会拿这个虚构读数做判定。违反 CLAUDE.md 第 3 条。
- **修复**：按 R1 改为 `UNVERIFIED`（`ok=False`、退出码 1）；不要用请求值写 GOOD 影子状态（保留原读数或标 STALE）；急停路径不提供跳过回读的开关。

### P2-7 Poller 单点错误触发整设备退避，拖累同设备其它点 `[新增][代码]`

- **位置**：`src/switchboard/state/poller.py:127-156`。
- **证据**：`_next_attempt` 是设备级闸门；一个地址写错/设备不支持的寄存器每 tick 失败一次，连续 3 个 tick 后整台设备退避（最长 60s），该设备所有点都不再刷新。
- **影响**：典型：energy_meter 的 `power_total` 地址错 → 整个 energy_meter 退避 → `main_breaker` 变 stale → IL-2 拦住 relay_3..8，Web 上所有点变 stale。
- **修复**：把确定性的 `ProtocolError`（点级）与 `TransportTimeout/Unavailable`（设备级）分开退避，或按 `(device, point)` 退避。

### P2-8 陈旧判定用墙钟；读失败把 `read_at` 重置为现在 `[新增][代码]`

- **位置**：`src/switchboard/state/shadow.py:39-58`、`:60-79`、`src/switchboard/models.py:135-136`、`src/switchboard/gateway.py:105-117`。
- **证据**：`age = now - read_at`，时钟回拨后为负 → 旧读数永不 stale → 互锁 fail-open；`gateway.read` 失败时重建 `PointReading` 未传 `read_at`，默认 `utcnow()`，旧值被标成“刚读取”。
- **影响**：NTP 步进/VM 快照恢复后状态可信度失真；运维界面/审计的时间戳误导。
- **修复**：同时记录单调时钟 `loop.time()`，陈旧与 min_interval 用它；`age<0` 一律按 stale；读失败保留 `last.read_at` 或增加 `last_good_at`。

### P2-9 确认 token 到期边界可重放；单次使用不跨进程 `[新增][代码]`

- **位置**：`src/switchboard/gateway.py:67`（`_used_tokens` 为实例字段）、`:436-448`（prune）、`src/switchboard/policy/engine.py:412-426`（verify）。
- **证据**：`_prune_used_tokens` 在 `expires <= now` 删除；`verify_token` 只在 `expires < int(now)` 拒绝。到期时刻 T 到 T+1 之间，token 已从 used 表删除但签名仍有效 → 可重放。设置 `SWITCHBOARD_CONFIRM_SECRET` 后，另一个 CLI 进程的 used 表为空，同一 token 在 TTL 内可再次使用。
- **影响**：破坏“单次使用”的文档承诺；高风险操作可在 TTL 内被重复确认执行。
- **修复**：统一过期边界（`int(now) >= expires` 拒绝）；used 表保留到 `expires + grace`；跨进程模式使用持久化 used 记录，或明确文档限制。

### P2-10 `verify_token` 对非 ASCII 签名抛 `TypeError` `[新增][实测]`

- **位置**：`src/switchboard/policy/engine.py:412-426`。
- **证据**：`hmac.compare_digest` 对含非 ASCII 字符的 str 抛 `TypeError`；`POST /api/confirm {"token":"x.9999999999.汉"}` → 500，`--confirm` 直接 traceback。
- **影响**：任意客户端可制造 500 与日志噪音；错误回执语义被破坏。
- **修复**：先校验签名为 32 位十六进制，或 `try/except TypeError` 返回 None。

### P2-11 `policy.yaml` 缺失静默返回空策略 `[新增][代码]`

- **位置**：`src/switchboard/config.py:172-179`。
- **证据**：`if not path.exists(): return PolicyConfig()`，不记日志；对比 devices 目录缺失直接 `ProfileError`。
- **影响**：文件被改名、打包漏掉时，站点互锁/确认规则全部消失，系统仍正常启动（档案级量程与 min_interval 还在，所以不是全放行）。
- **修复**：缺失时至少 warning；最好与 devices 的严格程度对齐 fail-fast。

### P2-12 启动 `refresh()` 串行读全部点，无总预算 `[新增][代码]`

- **位置**：`src/switchboard/config.py:67-82`、`src/switchboard/gateway.py:119-135`、`src/switchboard/transport/_modbus.py:244-260`。
- **证据**：`Runtime.start()` 串行 `gateway.refresh()` 读全部点；每点读失败按 `retries+1` 次超时重试；poller 首轮同理。
- **影响**：TCP 黑洞或掉线串口设备，13 个点单次 refresh 约 26s，期间 HTTP lifespan 不对外服务；设备退避要连续 3 个 tick 才生效（累计 70s+）。
- **修复**：refresh/tick 加总预算（或先 `probe()` 再全量读），首轮失败就按设备退避。

### P2-13 TCP 的 `connected` 只看缓存标志 `[新增][代码]`

- **位置**：`src/switchboard/transport/base.py:156-158`；RTU 已在 `src/switchboard/transport/modbus_rtu.py:144-159` 修正。
- **证据**：基类只检查 `_connected and _client is not None`；pymodbus 3.16 的 `client.connected` 在 `connection_lost` 后变 False，但基类不看它。
- **影响**：TCP 链路在 connect 成功后断开（从站重启、网线拔出）到下一次 I/O 失败之间，`Device.connected`、策略 `device_state`、Web 状态都仍显示在线。
- **修复**：基类 `connected` 同样要求 `getattr(self._client, "connected", True)`，或在链路回调里更新 `_connected`。

### P2-14 `unit_id` 无范围校验（0 为广播）；`timeout_s` 接受负数 `[新增][实测]`

- **位置**：`src/switchboard/transport/base.py:43-45`。
- **证据**：`TransportConfig` 接受 `unit_id=0/999`、`port=99999`、`baudrate=-5`、`timeout_s=-1`；pymodbus 3.16 接受 `device_id=0`。
- **影响**：档案笔误 `unit_id: 0` 时写帧以广播地址发出，所有从站都会执行，而本层仍等待应答，最终超时并报 `failed`——硬件其实已经动作。
- **修复**：`unit_id` 约束 1..247（广播需显式建模并走 `no_response_expected`）；`timeout_s` 加 `gt=0`，`port`/`baudrate`/`parity`/`bytesize`/`stopbits` 补校验。

### P2-15 `MockTransport` 对任意地址返回 0、写任意地址都成功 `[新增][代码]`

- **位置**：`src/switchboard/transport/mock.py:69-101`。
- **证据**：读未预置地址返回 0，写任意地址都成功，永远返回完整 `count`；seed/read 使用同一份 `word_order` 编码。
- **影响**：档案地址写成 1-based、地址差一、int32 跨错寄存器、`word_order` 配反时，Mock 测试仍然通过，离线全绿给出现场虚假信心。真实设备会返回 IllegalDataAddress 或数量级错误。
- **修复**：给 Mock 增加地址空间/点表边界（越界抛 `ProtocolError`）、未预置地址读取报错，或为每类档案保留真实 pymodbus 从站冒烟用例。

### P2-16 CLI `chat` 在 async 中阻塞 `input()` `[新增][代码]`

- **位置**：`src/switchboard/cli.py:479-521`（`line = input("> ").strip()`）。
- **影响**：默认 `mode: poll` 下，用户思考/输入期间 poller 停止刷新、审计 writer 不消费队列；影子状态变旧，下一次写入的互锁会 fail-closed。违反 CLAUDE.md“不要在 async 函数里调用阻塞 IO”。
- **修复**：`await asyncio.to_thread(input, "> ")` 或改用异步控制台读取。

### P2-17 CLI `chat` 不展示待确认操作，token 被静默丢弃 `[新增][代码]`

- **位置**：`src/switchboard/cli.py:479-521`、`src/switchboard/agent/session.py:78`（下一轮 `_pending.clear()`）。
- **影响**：策略要求确认时，CLI 用户永远无法完成操作，也没有提示；token 丢失，用户可能误以为已执行或反复重试。
- **修复**：每轮后打印 pending 列表和 token，提供 `y/n` 交互调用 `gateway.confirm()`，或至少提示在另一终端用 `set --confirm`（需同一 `SWITCHBOARD_CONFIRM_SECRET`）。

### P2-18 `/api/chat` 构造错误 500；LLM 无超时且全局串行 `[R5][新增补充][代码]`

- **位置**：`src/switchboard/server.py:373-382`（`session_for` 在 `try` 外）、`:216-233`、`src/switchboard/agent/llm.py:85-95`、`src/switchboard/agent/factory.py:30-35`。
- **证据**：`build_llm()`/`llm_config.provider()` 抛 `SettingsError`/`LLMError` 时不在 `try` 内 → 无信息 500；`complete()` 没有 `asyncio.timeout`；Anthropic 的 `spec.timeout_s` 未传给 client；所有会话共用 `app.state.chat_lock`。
- **影响**：缺 key/未知 provider 只显示“服务器错误”；一个慢请求阻塞所有客户端的所有对话；`/api/chat` 无法取消。
- **修复**：`session_for` 捕获 `SettingsError → 400`、`LLMError/RuntimeError → 502`；给 `complete()` 加超时并把 `timeout_s` 传给 Anthropic；改成每会话锁 + 全局并发上限。

### P2-19 会话历史无上限，超上下文后该会话永久失败 `[新增][代码]`

- **位置**：`src/switchboard/agent/session.py:35`、`src/switchboard/agent/loop.py:58-87`。
- **影响**：历史只追加不裁剪；超上下文后 provider 报错，之后每次 `send()` 都再次超限，只能靠前端“新会话”绕过；API 客户端没有重置入口。
- **修复**：按 token/消息数截断或摘要旧轮次，保留最近工具配对；捕获 context-length 错误后自动压缩或重置；提供显式 reset。

### P2-20 `hardware_check --estop` 忽略 `--device`，且异常路径不清理 `[R3][新增补充][代码]`

- **位置**：`scripts/hardware_check.py:138`（`device_ids` 只用于读点）、`:209-212`（`emergency_stop()` 未传 `device_id`）、`:127-220`（无 `try/finally`）。
- **影响**：`--device sim --estop` 会断开其它设备的全部可写输出，现场演练可能误停真实负载；读点/写入循环中任一 `ProfileError` 在 `stop()` 之前抛出时，审计队列不排空、transport 不关闭。
- **修复**：有 `--device` 时把过滤后的设备集合传给急停，并在报告里写明急停范围；`_run` 主体包进 `try/finally: await runtime.stop()`。

### P2-21 `soak` 把 REJECTED/CONFIRM_PENDING 当作通过 `[新增][代码]`

- **位置**：`scripts/soak.py:171-176`。
- **证据**：`failed` 只统计 FAILED/VERIFY_MISMATCH/UNVERIFIED；`ok = ... and failed == 0`。
- **影响**：`--write-every` 快于 `min_interval` 时绝大多数写入被拒，或策略要求确认时全部 `confirm_pending`，脚本仍打印“结果：通过”，产出虚假稳定性证据。
- **修复**：任何非 APPLIED 回执计入失败，或至少要求 `APPLIED > 0` 且 `REJECTED/CONFIRM_PENDING == 0`。

### P2-22 系统提示与 `list_devices` 把网络地址/串口发给第三方模型 `[新增][代码]`

- **位置**：`src/switchboard/agent/context.py:54`（`registry.describe()`）、`src/switchboard/devices/profile.py:370-379`、`src/switchboard/transport/base.py:61-70`、`src/switchboard/skills/builtin/meter.py:27-52`。
- **证据**：`transport.describe()` 返回 `modbus_tcp 192.168.x.x:502 unit=...` / `modbus_rtu COM3@9600 ...`，被拼进 system prompt 和 `list_devices` 摘要。
- **影响**：现场内网 IP、端口、串口号、从站号进入第三方模型上下文，与 README“agent 看不到设备地址”的声明不符。
- **修复**：为 LLM 单独生成只含设备 id/名称/点标签的描述，`transport.describe()` 留给 CLI/Web/审计。

### P2-23 默认配置下二次确认在 agent 路径不可达 `[新增][设计缺口][代码]`

- **位置**：`config/policy.yaml:6`（`confirm_threshold: high`）、`:41-44`（CF-high `risk_at_least: high`）、`src/switchboard/skills/builtin/switch.py:28,78`（LOW）、`src/switchboard/skills/builtin/scene.py:30`（MEDIUM）。
- **证据**：暴露给模型的 Skill 没有 HIGH 风险；全局阈值 `high` 先短路，CF-high 永不命中。
- **影响**：Web 的确认弹窗/`/api/confirm` 在默认配置下实际不会被 agent 操作触发；需要确认时只能写 scoped `require_confirm`（`risk_at_least: medium/low`）。
- **修复**：明确产品语义；若希望场景需要确认，把 `SetSceneSkill.risk` 设为 HIGH，或在 policy.yaml 给关键点加 `require_confirm`。

### P2-24 测试空白：回读用例未证明写已下发，多个安全分支无测试 `[R8][新增补充][代码]`

- **位置**：`tests/test_gateway.py:55-66`、`tests/test_fault_drills.py:69-83`、`tests/test_audit.py:180-205`、`tests/test_policy_rules.py`、`tests/test_p2_fixes.py:307-347`。
- **证据**：
  - `fail_next_write` 用例只断言 status/verified/detail/warning，没有断言 `write_log`——无法区分“设备没执行”和“系统没下发”。
  - `static` 拒绝（只读点/未知点/类型不符）没有 gateway 级用例。
  - `SetLevelSkill` 没有成功路径测试（唯一调用是故意用在开关点上报错）。
  - 互锁 `above`/`below`/`in` 三个分支没有引擎级正反例。
  - `--no-verify` 分支没有测试。
  - poller 退避用例依赖真实时钟，端口测试有 TOCTOU。
- **影响**：这些安全分支被改坏时，200 项测试仍会全绿。
- **修复**：补 `write_log` 断言、static/SetLevel/互锁操作符用例、`--no-verify` 语义用例；poller 退避注入可控时钟；端口用 `port=0` 读取实际端口。

### P2-25 安全字段拼写错误被 pydantic 静默忽略 `[新增][实测]`

- **位置**：`src/switchboard/devices/profile.py:57-60`、`:296-299`、`src/switchboard/transport/base.py:24`、`src/switchboard/policy/engine.py` 的各模型、`src/switchboard/devices/resolver.py:27-30`、`src/switchboard/models.py:300-305`。
- **证据**：这些模型只设 `ConfigDict(frozen=True)`，默认 `extra="ignore"`；实测 `PointSpec(..., max_vlaue=100)` 不报错，`max_value is None`。
- **影响**：`max_value`/`min_value`/`stale_after`/`min_interval`/`emergency_value`/`exclusive_write` 等键名拼错时，“看起来配了保护，实际全没生效”。
- **修复**：上述模型统一 `extra="forbid"`。

### P2-26 审计缺少 `decision.reason` 与 `receipt.detail` `[R4][代码]`

- **位置**：`src/switchboard/policy/audit.py:47-65`（`AuditRecord` 字段）、`:379-402`（`record()`）。
- **证据**：`AuditRecord.reason` 存的是 `command.reason`；`decision.reason`（哪条规则、为什么拒绝/要求确认）与 `receipt.detail`（写入失败/回读不一致的具体原因）都不落盘。
- **影响**：现场从 JSONL 只能看到 `status`/`rule_id`，无法区分未连接、传输错误、编码错误或具体拒绝原因；进程退出后内存记录消失。
- **修复**：`AuditRecord` 增加 `decision_reason`、`detail`（向后兼容），`record()` 从 `receipt.decision.reason`、`receipt.detail` 填充；CLI/Web 显示。

---

## P3

### P3-1 `read_jsonl` 截断文件直接崩溃 `[新增][实测]`

- **位置**：`src/switchboard/policy/audit.py:78-102`（`Path.read_text(encoding="utf-8-sig")`）。
- **证据**：文件截断在多字节 UTF-8 中间时抛 `UnicodeDecodeError`（`ValueError` 子类）；`cli.py:296-301` 只捕获 `OSError`。
- **影响**：断电/崩溃恰好截断在中文中间，`switchboard audit --file` traceback，一条记录都看不到——最需要审计的事故现场。
- **修复**：二进制读入、按 `\n` 切分后逐行 `decode("utf-8", errors="replace")`，坏行进 `problems`。

### P3-2 审计轮转在 Windows 与其他进程冲突；`stop()` 队列满丢记录 `[新增][代码]`

- **位置**：`src/switchboard/policy/audit.py:296-339`（`rename` 活动文件）、`:229-246`（哨兵入队失败被 suppress）。
- **影响**：`serve` 与 CLI `set` 共用 `audit/audit.jsonl` 时，轮转窗口内 `PermissionError` → writer 无限退避并保持 degraded；关闭时队列满则丢记录且不补写。
- **修复**：轮转改为直接打开新文件名而不 rename 活动文件，或使用跨进程锁/单写者；`stop()` 逐条 drain-with-timeout。

### P3-3 `archive_release` 跟随符号链接；输出 zip 可能自包含/截断 `[新增][代码]`

- **位置**：`scripts/archive_release.py:67-93`（`is_file()`/`stat()`/`write()` 均跟随链接）、`:96-123`、`:148-155`。
- **影响**：`config/`/`docs/` 下指向仓库外的符号链接会把目标内容打进发布包；`--output docs/release.zip` 且文件已存在时会先进入 `files`，再被 `"w"` 截断，manifest 哈希与内容不一致。
- **修复**：跳过 `path.is_symlink()`；输出路径从未归档集合中排除；先写临时文件再 `replace`。

### P3-4 `switchboard audit`（不带 `--file`）永远是空的 `[新增][代码]`

- **位置**：`src/switchboard/cli.py:276-307`。
- **证据**：内存分支 `rt = await _prepare(args); records = list(rt.audit)`；每个 CLI 进程都是新内存，`_prepare` 只做连接与读，不产生审计。
- **影响**：用户执行 `set` 后再执行 `audit`，看到“（暂无审计记录）”，容易误判“没发生过操作”。
- **修复**：默认读取 `runtime.yaml` 的 `audit.path`（等价自动加 `--file`），或在帮助里明确说明。

### P3-5 `switchboard read` 读数失败仍退出码 0 `[新增][代码]`

- **位置**：`src/switchboard/cli.py:217-232`。
- **影响**：设备离线/地址错/传感器越界时，自动化/巡检脚本会把失败当成功。
- **修复**：`quality is not GOOD` 时返回非零，或提供显式 `--allow-degraded`。

### P3-6 `SkillContext` 实际暴露 registry/Device，结构性旁路声明不成立 `[新增][代码]`

- **位置**：`src/switchboard/skills/base.py:39-54,70-71`、`src/switchboard/devices/device.py:27-31,71-80`、`src/switchboard/models.py:163`。
- **影响**：任何新增/第三方 Skill 都可以 `ctx.device(id).write_point(...)` 或 `.transport.write(...)` 绕过策略、回读、审计；`DeviceCommand(..., emergency=True)` 也可由任意调用方构造并触发 policy 的急停短路。现有内置 Skill 没有这样做（grep 确认），属于潜在旁路。
- **修复**：Skill 侧只注入只读 registry 门面（无 `write_point`/`transport`），或把写方法收窄为 gateway 专用；`emergency=True` 只允许 `emergency_stop()` 内部构造。

### P3-7 Web mock 按钮无错误处理；`stateBusy` 无超时 `[新增][代码]`

- **位置**：`src/switchboard/web/app.js:409-459`、`:13-26`、`:177-202`。
- **影响**：服务器不可用时 `offline`/`exception` 按钮产生未处理 rejection，界面无反馈；一次 `/api/state` 永不返回会让 `stateBusy` 永远为 true，后续定时刷新全部静默跳过。
- **修复**：所有按钮 handler 包 `try/catch` + toast；`api()` 加 `AbortSignal.timeout`，超时后释放 `stateBusy` 并显示错误。

### P3-8 会话淘汰可能关闭正在使用的 LLM 客户端 `[新增][代码]`

- **位置**：`src/switchboard/server.py:209-215`、`:235-247`、`:373-374`。
- **影响**：超过 32 个会话且并发对话时，`_evict_sessions` 在 `chat_lock` 之外关闭最旧会话的 client，可能正好是另一个正在 `send()` 的会话；该请求失败并在历史里留下没有结果的用户消息。
- **修复**：淘汰时跳过正在 `send()` 的会话（会话级锁/引用计数），或在锁内淘汰。

### P3-9 Bearer token 比较非常量时间 `[新增][代码]`

- **位置**：`src/switchboard/server.py:202`。
- **影响**：理论上可远程计时侧信道推断 token；与 `PolicyEngine.verify_token` 的 `compare_digest` 写法不一致。
- **修复**：`hmac.compare_digest(received, f"Bearer {expected}")`，缺失/格式错误统一 401。

### P3-10 确认密钥无最小强度校验 `[新增][代码]`

- **位置**：`src/switchboard/config.py:260-265`。
- **影响**：`SWITCHBOARD_CONFIRM_SECRET=123456` 时，任何拿到已签发 token 的人可离线爆破密钥，伪造任意 `device|point|value` 的确认 token。
- **修复**：装载期要求 ≥32 字节或明确拒绝弱密钥。

### P3-11 默认配置下 `CF-high` 是死规则 `[新增][代码]`

- **位置**：`config/policy.yaml:41-44`、`src/switchboard/policy/engine.py:385-399`。
- **证据**：全局阈值 `confirm_threshold: high` 先返回 `risk_threshold`；CF-high 的 `risk_at_least` 也是 high，永远轮不到它。
- **影响**：示例配置里有一条看似生效、实际从不命中的规则；运维修改 CF-high 不会改变行为。
- **修复**：删除 CF-high，或改用低于全局阈值的 `risk_at_least` 并在注释说明二者关系。

### P3-12 策略级 `MinIntervalRule` 命中丢失配置 rule id `[新增][代码]`

- **位置**：`src/switchboard/policy/engine.py:370-374`。
- **证据**：命中频率时硬编码返回 `rule_id="min_interval"`，而不是配置里的 `MI-r1`；Range/Interlock/RequireConfirm 都返回各自的 `rule.id`。
- **影响**：审计无法回答是哪条频率规则拦下的；与 `policy-spec.md` 对 `rule_id` 的定义不一致。
- **修复**：命中策略 `MinIntervalRule` 时返回该 `rule.id`（档案层可保留 `min_interval`）。

### P3-13 回读 quality 未参与 `verified` `[新增][代码]`

- **位置**：`src/switchboard/gateway.py:365-372`。
- **证据**：只比较值，不检查 `readback.quality`；`tests/test_p2_fixes.py:329-347` 固化了“ERROR 质量 + 同值 → APPLIED”。
- **影响**：当前生产路径 ERROR 只来自越界解码（与值匹配互斥），不是现行 bug；但若 `Device.read_point` 以后对通信异常返回 error 而不是抛错，写会被误报 applied，且该测试会阻止修复。
- **修复**：明确契约（readback quality != GOOD 是否算证据），按契约修改代码与测试。

### P3-14 `/api/*` 回执序列化不含 `warning` `[新增][代码]`

- **位置**：`src/switchboard/server.py:102-124`、`src/switchboard/web/app.js`。
- **影响**：`exclusive_write: false` 设备回读不一致时，Web 操作者只看到 `verify_mismatch`，看不到“另一主站可能并发写入”的告警，容易误判设备故障。
- **修复**：`_receipt` 增加 `warning`，页面渲染。

### P3-15 `PointSpec.name` 可与字典键不一致 `[新增][代码]`

- **位置**：`src/switchboard/devices/profile.py:321-331`。
- **影响**：YAML 点里显式写 `name:`（非文档字段）且与键不同，或代码直接构造 `PointSpec` 时，下游全按 `spec.name` 寻址，`Device.spec()` 按字典键——会出现“没有点 '别名'”或空名点。
- **修复**：以字典键为唯一真源（去掉可写 `name` 或设为计算属性），或装载期强制 `name == key`。

### P3-16 `TransportConfig` 缺范围校验；点地址无 16 位上界 `[新增][实测]`

- **位置**：`src/switchboard/transport/base.py:29-58`、`src/switchboard/devices/profile.py:64`。
- **证据**：`unit_id=999`、`port=99999`、`baudrate=-5`、`timeout_s=-1` 都被接受；`address` 只要求 `ge=0`，int32 点放在 65535 会读到 65536。
- **修复**：补 `unit_id 1..247`、`port 1..65535`、`baudrate > 0`、`parity ∈ {N,E,O}`、`bytesize/stopbits` 枚举、`timeout_s > 0`；地址校验 `address + register_count <= 65536`。

### P3-17 写多寄存器/多线圈未校验 Modbus 帧上限 `[新增][代码]`

- **位置**：`src/switchboard/transport/_modbus.py:88-95`。
- **证据**：读有 2000/125 上限，写没有；FC16 上限 123 个寄存器、FC15 上限 1968 位。
- **影响**：当前 `Device` 最多写 2 个字，是潜在缺陷；未来直接调用 `Transport.write()` 传超长列表会发非法帧。
- **修复**：写入路径补 123/1968 上限校验。

### P3-18 所有 `ProtocolError` 都不重试，包括瞬时空/短响应 `[新增][代码]`

- **位置**：`src/switchboard/transport/_modbus.py:255-257`、`:110-128`。
- **影响**：总线干扰导致的一次截断/空响应不会按 `retries` 重试，直接被标成读失败，与“读可以重试”的声明不一致。
- **修复**：区分“从站异常码”（确定性，不重试）与“帧不完整/空响应”（可重试）。

### P3-19 RTU transport 关闭后不可重连 `[新增][代码]`

- **位置**：`src/switchboard/transport/modbus_rtu.py:168-170,202-211`。
- **影响**：`close()` 置 `_released=True`，此后 `_make_client` 永久抛 `TransportUnavailable("已关闭")`；同一进程 start→stop→start 时所有 RTU 设备永久离线，TCP 正常。
- **修复**：重连时重新向 bus pool acquire，或让 `close()` 可撤销（区分“释放引用”与“永久关闭”）。

### P3-20 `Runtime.start` 无锁，并发调用可能起两个 poller `[新增][代码]`

- **位置**：`src/switchboard/config.py:67-82`、`src/switchboard/state/poller.py:92-97`。
- **影响**：HTTP lifespan 与测试/嵌入宿主并发调用时，`_started` 检查与 `poller.start()` 之间存在 await，可能创建两个 poller 任务。
- **修复**：`Runtime.start` 加 `asyncio.Lock`。

### P3-21 `soak --duration nan` 可能死循环 `[新增][代码]`

- **位置**：`scripts/soak.py:290-294`。
- **证据**：`args.duration <= 0` 对 NaN 为 False；`end = start + nan`，`now >= end` 恒 False。
- **修复**：用 `math.isfinite` 校验 duration/poll-interval/sample-every。

### P3-22 `ShadowState` 淘汰是 FIFO 不是 LRU `[新增][代码]`

- **位置**：`src/switchboard/state/shadow.py:27-32`。
- **影响**：重复更新的热点 key 不会移到队尾，容量满时可能先淘汰热数据（当前容量 4096，点数远小于此，实际影响低）。
- **修复**：更新时 `pop` 再插入，或用 `OrderedDict.move_to_end`。

### P3-23 `selftest` 的审计检查只数内存条数 `[R2][代码]`

- **位置**：`src/switchboard/cli.py:456-457`。
- **影响**：审计目录不可写/磁盘满时，`selftest` 仍 8/8 通过，质量门给出错误的安全结论。
- **修复**：同时断言 `rt.audit.degraded is False`，或在启动后检查落盘文件存在且可追加。

### P3-24 未接线能力/死代码 `[R9][代码]`

- **位置**：`src/switchboard/policy/engine.py:244-252`（`watch_points` 只被测试调用）、`src/switchboard/devices/device.py:82-91`（`probe` 无调用）、`src/switchboard/state/shadow.py:83-86`（`forget` 无生产调用）、`src/switchboard/policy/audit.py:409-410`（`since` 无生产调用）。
- **影响**：`watch_points` 未接线正是 P1-2 的一半；其余是维护性负担。
- **修复**：按 R9 接线或删除，并在文档说明。

### P3-25 文档残留旧结论 `[R7][代码]`

- **位置**：`docs/harness-plan.md:23,398,416,420`、`docs/policy-spec.md:163-169`、`docs/architecture.md:146`。
- **影响**：默认 pull/2s、审计“1s 定时 flush”、“实测 OpenAI/DeepSeek/通义”、token“确认成功后立即作废”等表述与代码不一致。
- **修复**：按代码实测改文档；token 语义统一为“复核通过、执行前标记 used”。

---

## 已核查无问题（避免误伤）

- **没有越过 gateway 的活跃写路径**：`Transport.write` 只在 `devices/device.py:80` 被 `Device.write_point()` 调用，后者只在 `gateway.py:351` 被调用；CLI、脚本、HTTP、场景、急停均走 `gateway.write/emergency_stop`。`/api/mock/seed` 与 `registry._apply_initial` 的 `seed_words` 只对 `MockTransport` 生效。
- **急停确定性**：`emergency_stop()` 不调 LLM、不生成/校验确认 token、不进入会话队列；`_evaluate` 的急停短路位于 device_state/interlock/min_interval/confirm 之前，静态可写性、类型、档案量程与 `RangeRule` 保留；影子读数 `error` 不阻断下发；离线返回 FAILED 而非 REJECTED。`emergency_safe_value` 回退顺序与 `emergency_stop:false` 排除正确。
- **回读语义（主路径）**：默认 `verify_readback=True`；回读抛 `TransportError` → `UNVERIFIED`/`ok=False`；值不一致 → `VERIFY_MISMATCH`；`exclusive_write=false` 时 warning 同时进入回执、审计与 CLI。
- **`confirm()` 复核**：用当前影子快照重跑 `evaluate`（risk=LOW，batch_size=1），interlock/range/device_state 变化会在下发前返回 REJECTED；token HMAC 绑定 `设备|点|值|规则|过期时刻`，规则 id 禁止 `.`/`|`；同进程立即重放被拒；token 不进 tool_result/审计。
- **批量语义**：逐条串行、逐条审计、部分成功如实汇总、不回滚；同批重复点返回 `duplicate_point`，不会产生第二次总线写。
- **传输层（主路径）**：写不重试/不重放，读才重试；同设备（RTU 为同一串口总线）共用 `asyncio.Lock`，帧不交错；异常归一化为 `TransportError` 子类；`close()` 在 pymodbus 3.16 是同步方法，无未 await 协程。
- **编解码（可表示范围内）**：16/32 位、有符号/无符号、float32、big/little 字序往返正确；寄存器数量、FC05/06/15/16 选择正确；位响应按字节补齐时截断到 `count`。
- **Agent/HTTP 安全面**：工具分发只暴露注册且 `exposed=True` 的 Skill；未知工具/参数错误/内部异常都转 `is_error` tool_result；未发现 `eval`/`exec`/`shell=True`；前端全部 `textContent` 渲染，无 XSS；密钥只从环境变量读，不进审计/提示词；非回环且无 token 时 `require_startable()` 与 lifespan 都 fail-closed。
- **质量门**：`tests/` 200 项通过；`ruff`、`mypy` 通过。

---

## 附录 A：五条约束核对

| 约束 | 结论 |
|---|---|
| 1 唯一写入口 | 主路径通过；`SkillContext` 暴露 registry/Device → 结构性旁路（P3-6） |
| 2 Skill 不碰设备地址 | 通过；系统提示/`list_devices` 把 host:port 发给模型（P2-22） |
| 3 写后必回读 | 主路径通过；`--no-verify`（P2-6）、float32 容差（P1-4）、ERROR 回读 quality 未参与（P3-13） |
| 4 急停确定性 | 不调 LLM/不确认；CLI 急停前全量预热（P1-5）、无写栅栏（P0-1）、`connected` 短路（P2/见 P0 相关） |
| 5 状态带时间戳/质量 | 主路径通过；NaN→GOOD（P1-1）、墙钟陈旧（P2-8）、错误回退 `read_at` 重置（P2-8） |

## 附录 B：R1–R10 对照

| 计划项 | 本清单对应 |
|---|---|
| R1 `--no-verify` 仍 applied | P2-6（补充：影子状态被写成 GOOD） |
| R2 selftest 只数内存 | P3-23 |
| R3 `hardware_check --estop` 忽略 `--device` | P2-20 |
| R4 审计缺 decision.reason | P2-26 |
| R5 HTTP 500 | P2-18 |
| R6 点表入口 | 功能缺口，未列为缺陷 |
| R7 文档旧结论 | P3-25 |
| R8 测试空白 | P2-24（补充 static/SetLevel/互锁操作符/write_log 断言） |
| R9 死代码/未接线 | P3-24（`watch_points` 未接线同时是 P1-2 的一半） |
| R10 质量门前置 | 未复跑 hooks；`ruff`/`mypy` 本身通过 |

## 附录 C：验证方法与未能验证项

- **实测**：用仓库 `.venv`（Python 3.12、pymodbus 3.16.3、FastAPI 0.165.2、Starlette 1.10）直接构造 `CommandGateway`/`PolicyEngine`/传输层，复现了 P0-1、P1-1、P1-2、P1-3、P1-4、P1-6、P1-9、P2-1、P2-3、P2-4、P2-5、P2-6、P2-10、P2-14、P2-25、P3-1、P3-16 等。
- **代码路径确认**：其余项通过阅读调用链、pymodbus/FastAPI 源码或现有测试确认。
- **未验证**：M6.3 RTU 真实串口、M6.4 TCP 真设备、M6.5 8h 稳定性、M6.6 多主站现场现象、M4.6 真模型冒烟；结论均来自离线代码与 Mock/模拟 TCP。

## 建议修复顺序

1. **P0-1**：gateway 全局写锁 + 急停 epoch/闩锁；同时清空 pending、Web 急停按 receipts 反馈（P1-6/P1-7）。
2. **P1**：NaN/Inf 全链路（P1-1）、整数位宽（P1-3）、float32 容差（P1-4）、pull 模式刷新（P1-2）、CLI 急停不预热（P1-5）、策略引用校验（P1-9）、CSRF/Host（P1-8）。
3. **P2**：审计恢复/writer 存活（P2-4/P2-5）、写超时与未知点回执（P2-2/P2-3）、配置 `extra="forbid"`（P2-25）、TCP connected（P2-13）、CLI/会话可用性（P2-16/P2-17/P2-19）。
4. **P3 + 测试**：补 `write_log`/static/SetLevel/互锁操作符用例（P2-24），再处理 P3 列表与真机冒烟。
