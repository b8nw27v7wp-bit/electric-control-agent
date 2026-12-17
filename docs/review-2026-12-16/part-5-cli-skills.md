# 代码审查 2026-12-16 — part 5：CLI 与内置 Skill

范围：`src/switchboard/cli.py`、`skills/base.py`、`skills/registry.py`、`skills/builtin/*`，
以及 `tests/test_agent.py`、`test_cli_dry_run.py`、`test_cli_policy.py`、`test_scene.py`、
`test_schedules.py`、`test_history.py`、`test_review_medium_agent.py`。

## 结论速览

发现 16 项：medium 8 项、low 8 项、high/critical 0 项。

---

### [MEDIUM] `switchboard stop --device <不存在的设备>` 会先置位共享急停闩锁并作废定时任务授权，然后才因设备不存在报错退出
- **File**: `src/switchboard/cli.py:329-350`（调用点 337）；根因在 `src/switchboard/gateway.py:639-647`
- **Category**: safety
- **Confidence**: high
- **Evidence**:
  ```python
  # cli.py:337
  receipts = await rt.gateway.emergency_stop(device_id=args.device, actor="cli-estop")
  ```
  `CommandGateway.emergency_stop()` 在解析目标设备之前就先执行：
  ```python
  # gateway.py:639-646
  now = utcnow()
  self._latch_estop(now, actor=actor, reason=reason)   # 本地+共享 SQLite 闩锁、代次+1、钩子 register_estop 作废全部已批准任务
  if devices is not None:
      targets = [self._registry.get(item) for item in devices]
  elif device_id is not None:
      targets = [self._registry.get(device_id)]        # 未知设备 -> ProfileError
  ```
  `_latch_estop()` 还会调用运行时注入的 `_estop_hook`（`config.py:544-552`），在启用调度器时执行 `ScheduleStore.register_estop()` 推进共享急停代次并把所有已批准任务改成 `needs_reapproval`。CLI 自己只做了 `rt.start(prewarm=False)`（已连接全部设备），没有先校验 `--device`。
- **Failure scenario**: 现场人员输错设备名执行 `switchboard stop --device dhw_plnat --config config`（或指向一个没有任何可写输出点的设备，`commands` 为空同样在闩锁之后返回 `[]`）。结果：共享 `estop_state.db` 被置 `halted=1`、`generation` 递增、所有已批准定时任务授权被作废；但没有任何设备收到急停命令，CLI 只打印 `配置错误：没有设备 'dhw_plnat'` 并退出 2。正在运行的 `serve` 进程随后拒绝所有普通写入（直到有人发现并 `resume`），而操作者很可能以为这次命令“没生效”。此外异常在 `rt.stop()` 之前抛出，运行时未 `stop()`。
- **Suggested fix**: 在 `cli._prepare`/`rt.start()` 之前校验 `args.device in rt.registry`（未知设备或该设备没有任何 `emergency_stop` 可写点时直接打印错误并返回 2，不触碰急停状态）。更彻底的做法是在 `CommandGateway.emergency_stop()` 中先解析 `targets`/构造 `commands`，再调用 `_latch_estop()`；`_stop` 用 `try/finally` 保证 `await rt.stop()`。
- **Tests**: 增加测试：临时 config（启用 scheduler）下执行 `cli.main(["stop", "--device", "typo", "--config", ...])`，断言退出码 2、`SqliteEstopState.snapshot().halted is False`、已批准任务仍为 `approved`；再测一个无输出点的设备 id 同样不置闩锁。

---

### [MEDIUM] `set --dry-run` 可能给出 `allow`，而真实 `set` 会被 `device_state` 拒绝（预热与预演看到的快照不同）
- **File**: `src/switchboard/cli.py:293-317`（296、310-317）；`src/switchboard/gateway.py:291-343`、`533-543`、`920-942`
- **Category**: correctness
- **Confidence**: high
- **Evidence**:
  ```python
  # cli.py:296
  rt = await _prepare(args, prewarm=not args.dry_run)
  ...
  decision = await rt.gateway.preview(command, risk=risk)
  ```
  `preview()` 在评估前只做 `await self._refresh_interlock_points()`（`gateway.py:320`），只刷新 `policy.watch_points()` 即互锁条件点；而策略第 4 步设备状态检查读取的是**目标点自己的影子读数**：
  ```python
  # policy/engine.py:533-543
  if not device.connected:
      return PolicyDecision.deny("device_state", ...)
  current = ctx.snapshot.get((command.device_id, command.point))
  if current is not None and current.quality is Quality.ERROR:
      return PolicyDecision.deny("device_state", "…上次读数异常，拒绝在不可信状态下写入")
  ```
  真实 `switchboard set` 走 `prewarm=True` 的 `rt.start()`，会 `gateway.refresh()` 读全部点（含目标点），读失败/越界时影子状态为 `ERROR`；`--dry-run` 跳过预热，目标点在快照里缺席（`current is None`），设备状态检查不会拒绝。已用 `support.make_rig()` 验证：设备已连接、目标点读返回 `ProtocolError` 时 `gateway.preview(cmd)` 返回 `allow`，而读取后 `gateway.write(cmd)` 返回 `rejected device_state`。
- **Failure scenario**: 现场某点地址错误/从站异常码/传感器越界（设备连接仍然成功）。`switchboard set dev pt 60 --dry-run` 输出 `判定：allow`、退出 0；紧接着不带 `--dry-run` 执行同一命令，`rejected device_state`、退出 1。预演结果与执行结果矛盾，巡检/变更前置检查会误判。
- **Suggested fix**: 让 `preview()` 在目标点影子读数缺失/过期/`ERROR` 时按需 `await self.read(command.device_id, command.point)`（只读，不写审计），或在 `cli._set` 的 `--dry-run` 分支先 `await rt.gateway.read(device.id, spec.name)` 再 `preview()`。两者都能使 `--dry-run` 与真实 `set` 看到同一目标点质量。
- **Tests**: 在 `tests/test_cli_dry_run.py`/`test_gateway_preview.py` 增加：mock 设备连接成功后令目标点读取抛 `ProtocolError`（如设置 `MockTransport.exception_code` 或构造点级失败），断言 `preview()` 返回 `DENY`/`device_state`；或使用子进程配置加一个读越界初值的点，断言 `--dry-run` 与执行判定一致。

---

### [MEDIUM] `switchboard policy check` 在 `policy.yaml` 缺失时输出“策略校验通过：0 条规则”并退出 0，与热更新前置自检语义相反
- **File**: `src/switchboard/cli.py:434-453`（446）
- **Category**: api-contract
- **Confidence**: high
- **Evidence**:
  ```python
  # cli.py:443-450
  root = Path(args.config)
  profiles = load_devices(root / DEVICES_DIRNAME)
  registry = DeviceRegistry.build(profiles, default_transport_factory)
  config = load_policy(root / POLICY_FILENAME, registry)
  print(f"策略校验通过：{len(config.rules)} 条规则，…")
  ```
  `load_policy()` 对缺失文件采取启动期离线语义（`config.py:371-377`）：记一条 warning 后返回空的 `PolicyConfig()`。但 `Runtime._load_policy_for_reload()`（`config.py:231-247`）把“文件不存在”和“规则清空”都视为热更新失败并抛 `PolicyConfigError`。CLAUDE.md 明确写着“CLI `policy check` 做重载前自检”。
- **Failure scenario**: 运维误删/移走 `policy.yaml` 后先跑 `switchboard policy check --config config`，得到 `策略校验通过：0 条规则，确认阈值 high` 且退出码 0；随后在 Web 调用 `/api/policy/reload` 得到 400 拒绝，或重启 `serve` 后所有站点互锁与确认规则实际为空（启动路径仍容忍缺文件）。自检给出了错误的“通过”结论。
- **Suggested fix**: `_policy` 中在 `load_policy` 前检查 `(root / POLICY_FILENAME).exists()`，不存在打印错误并返回 2；或者直接复用 `Runtime._load_policy_for_reload()` 的检查逻辑（同时拒绝装载后规则为空且…）。作为“重载前自检”，还应顺带验证 `signals.yaml`/`scenes.yaml`（`load_signals` + `load_scenes` + `validate_scenes`），避免 policy check 通过但 `build_runtime`/`serve` 因场景引用缺失信号而失败。
- **Tests**: `test_cli_policy.py` 增加：复制配置后删除 `policy.yaml`，断言 `policy check` 退出码 2 且不打印“校验通过”；再增加 scenes 引用不存在信号时 policy check 非 0 的用例。

---

### [MEDIUM] 场景 `percent` 步骤绕过 `set_level` 的单位/量程校验：缺 min/max 时静默按 0..100 换算，非 `%` 点也被接受
- **File**: `src/switchboard/skills/builtin/scene.py:47-83`（61-70）；对照 `src/switchboard/skills/builtin/switch.py:97-112`
- **Category**: safety
- **Confidence**: high
- **Evidence**:
  ```python
  # scene.py:61-70
  else:
      if spec.kind.is_bit:
          return SkillResult.failure(...)
      percent = step.percent or 0.0
      low = spec.min_value if spec.min_value is not None else 0.0
      high = spec.max_value if spec.max_value is not None else 100.0
      value = round(low + (high - low) * (percent / 100.0), 3)
  ```
  而 `SetLevelSkill` 对同一语义显式 fail-closed：
  ```python
  # switch.py:97-108
  # 必须带 '%' 单位与完整量程；温度设定点（°C）等其它工程值请用 set_temperature
  if spec.unit != "%": return SkillResult.failure(...)
  if spec.min_value is None or spec.max_value is None: return SkillResult.failure(...)
  ```
  `validate_scenes()`（`config.py:472-482`）装载期只校验 `resolver.resolve(step.signal)` 存在，不校验步骤类型与单位/量程。
- **Failure scenario**:
  1) 在 `scenes.yaml` 的错误配置里对 `fresh_air_unit_1_temp_setpoint`（min 18, max 28, unit °C）写 `percent: 50`：`set_level` 会拒绝，`SetSceneSkill` 却换算为 `23.0` 并写入，且正好落在策略 R-fresh-temp 的 18..28 内，回读成功——一次“百分比”场景操作把送风温度改成了 23℃。
  2) 对新加的数值点（如无 `min_value`/`max_value` 的转速/频率寄存器，uint16 0..1500）写 `percent: 50`：`set_level` 报“没有配置 min/max 量程”，场景却静默按 `0..100` 写入 `50`（实际期望 750）。
- **Suggested fix**: 抽一个共用的百分比换算校验函数（单位必须 `%`、min/max 必须都配置、`kind` 必须非位点），`SetLevelSkill` 与 `SetSceneSkill` 共用；并在 `validate_scenes()` 装载期对每个步骤做同样的 kind/unit/range 校验，让坏场景配置在启动时就报错。
- **Tests**: `tests/test_scene.py` 增加：percent 步骤指向 `unit="°C"` 的点 → 整批拒绝且 `write_log == []`；指向无 min/max 的 `%` 点 → 拒绝；`validate_scenes` 对上述坏步骤抛 `ProfileError`。

---

### [MEDIUM] `create_schedule` 创建 `set_level` 任务时不检查 `%` 单位与 min/max，能保存一条到点必然失败的任务
- **File**: `src/switchboard/skills/builtin/schedule.py:87-98`；对照 `src/switchboard/skills/builtin/switch.py:100-108`
- **Category**: correctness
- **Confidence**: high
- **Evidence**:
  ```python
  # schedule.py:87-98
  if args.skill == "set_level":
      if not args.target.strip(): raise ScheduleError(...)
      if args.percent is None: raise ScheduleError(...)
      try:
          _, spec = ctx.resolve(args.target.strip())
      except SignalError as exc:
          raise ScheduleError(str(exc)) from exc
      if not spec.effective_writable or spec.kind.is_bit:
          raise ScheduleError(f"{args.target} 不是可写的数值调节信号")
      return {"target": args.target.strip(), "percent": args.percent}
  ```
  缺少 `SetLevelSkill.run()` 里的 `spec.unit != "%"` 与 `min_value/max_value is None` 两道检查。后续 `target_skill.args_model.model_validate(action_args)` 只校验 `SetLevelArgs` 的 `target`/`percent` 类型和 0..100 范围，挡不住。已实测：用含 `temp_setpoint`（unit °C, 18..28）的 rig 调 `CreateScheduleSkill`，返回 `ok=True`、任务成功落库 `action_args={'target':'temp_setpoint','percent':50.0}`；而该任务每次到点执行 `SetLevelSkill.run` 都会因 `unit != "%"` 返回失败。同理，指向无 min/max 的 `%` 点也会通过创建、到点失败。
- **Failure scenario**: 用户在对话里说“每天 8 点把送风温度设到 50%（或把某设定调到一半）”，模型调用 `create_schedule(skill="set_level", target="fresh_air_unit_1_temp_setpoint", percent=50, ...)`，工具返回“已创建定时任务（待人工批准）+ 预计执行时间”。人工批准后，每次任务都失败（`SetLevelSkill` 拒绝），且 `schedule list` 里看起来是合法任务；与代码注释“用目标 Skill 自己的参数模型校验，避免保存一条到点必然失败的任务”的承诺不一致。
- **Suggested fix**: 在 `_action_args` 的 `set_level` 分支补上 `if spec.unit != "%": raise ScheduleError(...)` 与 `if spec.min_value is None or spec.max_value is None: raise ScheduleError(...)`；最好抽成与 `SetLevelSkill` 共用的校验函数，避免以后再次漂移。
- **Tests**: `tests/test_schedules.py` 增加 `CreateScheduleSkill` 用例：`set_level` 指向 °C 设定点 → `not result.ok` 且 `store.list_tasks()` 为空；指向无 min/max 的 `%` 点 → 同样拒绝。

---

### [MEDIUM] `schedule approve` 的“先查急停闩锁再批准”是跨连接/跨事务的检查-再执行，存在与并发急停竞态
- **File**: `src/switchboard/cli.py:498-519`（503-512）
- **Category**: concurrency
- **Confidence**: medium
- **Evidence**:
  ```python
  # cli.py:503-512
  if rt.gateway.halted:
      print("急停闩锁生效中，不能批准定时任务。", file=sys.stderr)
      return 1
  selected = store.approve_task(
      task_id,
      approved_by=args.by,
      policy_confirm_hash=rt.policy.confirm_policy_fingerprint(),
      approval_expires_at=now + timedelta(days=store.approval_ttl_days),
      now=now,
  )
  ```
  `rt.gateway.halted` 读的是 `estop_state.db`（`SqliteEstopState.snapshot()` 每次独立连接），`store.approve_task` 在另一个 `schedules.db` 的 `BEGIN IMMEDIATE` 事务里读取 `schedule_meta.estop_generation` 并写入 `approval_status=approved`、`approval_estop_generation=generation`。两步之间没有锁约束。`CommandGateway._latch_estop()` 先写 `estop_state.db` 的 `halted=1`，再由钩子 `register_estop()` 写 `schedules.db` 的 `generation+1` 并撤销已批准任务。
- **Failure scenario**: 时序：① CLI 读 `gateway.halted == False`；② 并发的 `serve`/另一 CLI 执行急停，完成共享闩锁与 `register_estop()`（generation 变为 1，此时尚无该待批准任务可撤销）；③ CLI 的 `approve_task` 事务此时开始，读到 generation=1，写入 `approval_status=approved, approval_estop_generation=1`，返回 0 并打印“已批准”。结果：在急停闩锁生效期间成功批准了无人值守任务。若 `serve` 正在运行，下一次 tick 会因 `halted` 调 `require_reapproval_for_all()` 把它改回待批准（缓解）；但若 `serve` 当时未运行或随后重启前已 `resume`，该任务带着与“急停后新代次”一致的授权，无需人工重新批准就会被 `claim_due_tasks()` 领取执行。
- **Suggested fix**: `approve_task` 返回后再次检查 `rt.gateway.halted`；若为真，立即把任务标记为 `needs_reapproval`/取消并返回非 0（或把 `halted` 状态检查放进批准事务读取的同一份共享状态里）。HTTP `/api/schedules/{id}/approve` 也需同样处理。
- **Tests**: 增加竞态测试：monkeypatch `store.approve_task` 在真正写库前先调用 `gateway.emergency_stop()`（或先置共享 `SqliteEstopState.latch`），调用 `cli.main(["schedule","approve",...])`，断言返回非 0 且任务最终不是 `approved`（或 `get_write_grant` 为 None）。

---

### [MEDIUM] `schedule approve/cancel` 忽略审计事件写入结果：审计降级时仍返回 0
- **File**: `src/switchboard/cli.py:531-539`
- **Category**: reliability
- **Confidence**: high
- **Evidence**:
  ```python
  await rt.audit.start()
  rt.audit.record_event(
      event,
      actor=f"cli:{getattr(args, 'by', 'cli')}",
      detail=detail,
      data={"task_id": selected.id},
  )
  await rt.audit.stop()
  return 0
  ```
  `AuditLog.record_event(...) -> bool`（`policy/audit.py:640-660`）在落盘端降级时返回 `False`；`JsonlSink.start()` 打开文件失败也会把 `degraded=True` 并让后续 `write()` 返回 `False`。这里既没有接收返回值，也没有检查 `rt.audit.degraded`。对比同一文件的 `_set`（第 326 行检查 `receipt.audit_ok`）和 `_stop`（第 346-350 行“审计降级时即使硬件动作成功，也要非零退出”）。
- **Failure scenario**: 审计目录只读/磁盘满时执行 `switchboard schedule approve <id> --config config`：任务在 `schedules.db` 中已被批准并签发无人值守授权，但“批准”这条审计事件没有落盘，CLI 仍然退出 0，脚本/现场人员看不到任何告警。之后任务可以无人值守写设备，却查不到是谁批准的（或审批记录缺失）。`cancel` 同样可能“已取消但无审计”仍返回 0。
- **Suggested fix**: 保存 `record_event` 的返回值并检查 `rt.audit.degraded`；失败时打印 `[warn] 审计降级：…` 并返回 1（或至少像 `_print_receipt` 一样显式在 stderr 告警并让退出码非 0），与 `_set`/`_stop` 的契约一致。
- **Tests**: 在 `tests/test_schedules.py` 或 `test_audit_cli.py` 增加：配置 `audit.path` 指向不可写位置（或 monkeypatch `AuditLog.record_event` 返回 False），调用 `cli.main(["schedule","approve",...])`，断言退出码非 0 / stderr 有审计告警。

---

### [MEDIUM] 历史与定时任务 Skill 在 `async def run()` 里直接做阻塞 SQLite IO，会卡住事件循环（包括同进程的 `/api/estop`）
- **File**: `src/switchboard/skills/builtin/history_data.py:77-89, 91-116, 118-148, 146-173, 199-241`；`src/switchboard/skills/builtin/schedule.py:157-174, 206-227, 247-267`
- **Category**: concurrency
- **Confidence**: high
- **Evidence**:
  ```python
  # history_data.py:63-75（run 内同步调用）
  if args.kind == "sessions":
      return self._sessions(store, args)          # 内部 store.list_sessions(...) 同步 SQLite
  ...
  # history_data.py:118-121
  window = store.energy_aggregate(since_ms=since_ms)   # 可能全表扫描 telemetry_samples
  totals = store.energy_totals()
  # history_data.py:211-213 / 232-233
  updated = store.rename_session(...)             # 同步 SQLite + list_sessions 子查询
  deleted = store.delete_session(...)
  # schedule.py:164 / 211 / 261
  task = store.create_task(...)                   # 同步 SQLite BEGIN/INSERT
  tasks = store.list_tasks(limit=50)
  task = store.cancel_task(task_id, ...)          # 同步 BEGIN IMMEDIATE（busy 等 5s）
  ```
  这些 Skill 的 `run()` 都是 `async def` 且没有任何 `await` 包住这些同步调用。仓库自己的约定（CLAUDE.md：“不要在 async 函数里调用阻塞 IO”；`history.py` 文档：“每个操作独立连接，因此可以在 asyncio.to_thread 里安全执行”）和 `SchedulerRunner`（`scheduling/runner.py:117, 125, 136, 193` 全部 `asyncio.to_thread`）/`server.py`（`/api/history/*`、`/api/schedules*` 都用 `to_thread`）都表明这些调用应放到线程里。Agent 会话在 HTTP 处理器中 `await session.send(...)`（`server.py:1463`），事件循环与 `/api/estop`、SSE 共用。
- **Failure scenario**: 历史库保留 30 天、5s 采样（约 51.8 万行）后，模型调用 `query_history(kind="energy", hours=730)`：`TelemetryStore.aggregate` 的 `MIN/MAX/AVG` 扫描与第二次峰值查询在事件循环线程上执行，耗时数百毫秒到数秒；这期间同进程的 `/api/estop`、SSE 推送、其他请求全部停住。更坏的情况是 `schedule approve/cancel` 时另一个进程持有 `schedules.db` 写锁，Skill 里的 `BEGIN IMMEDIATE`/`_connect` 会同步阻塞到 `busy_timeout`（5–10s），同样卡死急停 HTTP 入口。
- **Suggested fix**: 在 `run()` 里用 `await asyncio.to_thread(store.xxx, ...)` 包住所有 `HistoryCatalog` 与 `ScheduleStore` 调用（可把 `_sessions/_session/_energy/_energy_series` 改成 async 并在内部 `to_thread`；同步的辅助函数保留供线程内调用）。注意 `SkillContext` 里的 store 对象是线程安全的（SQLite 每次操作独立连接）。
- **Tests**: 增加一个包装了慢 store 的测试：store 方法在 `threading.Event` 上等待，`asyncio.create_task(skill.run(...))` 运行后在 await 前制造一个“事件循环心跳”协程，断言心跳在 store 放行前已推进；或简单断言 `QueryHistorySkill.run` 执行期间另一并发协程能获得调度。

---

### [LOW] 定时任务的下次执行时间在 Skill 摘要与 CLI 中按 UTC 展示，却声明按 `Asia/Shanghai` 解释
- **File**: `src/switchboard/skills/builtin/schedule.py:33-48`（36）、`215-223`（217）；`src/switchboard/cli.py:488-495`（493）、`515-518`（516）
- **Category**: correctness
- **Confidence**: high
- **Evidence**:
  ```python
  # schedule.py:36 / 217
  previews = [task.next_run_at.isoformat()]
  next_text = task.next_run_at.isoformat() if task.next_run_at else "无"
  ```
  `parse_when()`/`CronExpression.next_after()` 返回的是 UTC aware datetime（`cron.py:106-138`），`ScheduleStore` 也以 UTC 存取（`store.py:105-120`），所以 `task.next_run_at` 是 UTC。实测 `CreateScheduleSkill` 对 `when="0 8 * * *"`、时区 `Asia/Shanghai` 的摘要输出为 `预计执行时间：2026-12-17T00:00:00+00:00…`（即北京时间 08:00，但字符串看起来是 00:00）；`ListSchedulesSkill` 与 CLI `schedule list` 的 `下次 …` 同样输出 UTC。
- **Failure scenario**: 用户说“每天 8 点按天气调温”，模型从工具结果里拿到 `2026-12-17T00:00:00+00:00`，向用户复述“下次执行时间是 12 月 17 日 0 点”，与用户要求的 8 点相差 8 小时；CLI `schedule list` 在 `（Asia/Shanghai）` 旁打印 UTC 时间，现场人员容易误读。
- **Suggested fix**: 在 `_next_previews`、`ListSchedulesSkill`、`_schedule list/approve` 打印/组装摘要时统一转换为任务时区：`task.next_run_at.astimezone(ZoneInfo(task.timezone)).isoformat()`（可带 `+08:00`），或明确标注“UTC”。`data["next_runs"]` 也可同时给出带时区的本地时间。
- **Tests**: 在 `test_schedules.py` 对 `create_schedule`/`list_schedules` 断言摘要中的 `next_runs` 文本包含 `08:00:00+08:00` 而非 `T00:00:00+00:00`。

---

### [LOW] `query_history` 的 `hours` 参数对 `kind=sessions` / `session` 被静默忽略
- **File**: `src/switchboard/skills/builtin/history_data.py:44-50`（参数说明）、`77-89`（`_sessions`）、`91-116`（`_session`）
- **Category**: correctness
- **Confidence**: high
- **Evidence**:
  ```python
  # history_data.py:44-49
  hours: float = Field(default=0.0, ge=0, le=8760,
      description="只看最近多少小时；0 表示全部（energy_series 默认最近 24h）")
  # _sessions:77-78
  items = store.list_sessions(args.limit)   # 没有用 args.hours
  # _session:91-94
  record = store.load_session(...)          # 没有用 args.hours
  ```
  `_energy`/`_energy_series` 用 `_since_ms(args.hours)`，而 `sessions`/`session` 完全不看 `hours`；`ChatStore.list_sessions` 只有 `LIMIT` 没有时间过滤。
- **Failure scenario**: 模型调用 `query_history(kind="sessions", hours=1)` 想查“上一小时有哪些会话”，参数被接受且返回 `最近会话：` 列表（最多 20 条，可能包含几周前的会话）；模型据此回答“最近一小时有这些会话”，结论错误。
- **Suggested fix**: 对 `kind in {"sessions", "session"}` 也按 `hours > 0` 过滤（`updated_at` / 消息 `ts >= now - hours`，或给 `HistoryCatalog.list_sessions` 增加 `since` 参数）；如果确实只想让 `hours` 作用于用电查询，则把参数说明改为“仅 energy/energy_series 生效”，并在忽略时在 `summary`/`data` 里说明。
- **Tests**: 在 `tests/test_history.py` 构造 `updated_at` 早于 cutoff 的会话，调用 `QueryHistorySkill(kind="sessions", hours=1)`，断言旧会话要么被过滤要么返回说明；`kind="session", hours=1` 同理。

---

### [LOW] Skill 参数模型非严格：布尔/字符串会被悄悄强转成 `percent` / `temperature_c` / `on`
- **File**: `src/switchboard/skills/builtin/switch.py:17-22, 69-74`；`src/switchboard/skills/builtin/temperature.py:49-59`；`src/switchboard/skills/builtin/schedule.py:107-133`；`src/switchboard/skills/builtin/history_data.py:34-50`
- **Category**: correctness
- **Confidence**: high
- **Evidence**: `agents/loop.py:213` 用 `skill.args_model.model_validate(call.arguments)`（默认非严格模式）。实测：
  ```text
  SetLevelArgs(target='x', percent=True)  -> percent=1.0
  SetTemperatureArgs(target='x', temperature_c=True) -> temperature_c=1.0
  SetSwitchArgs(target='x', on='false')   -> on=False
  QueryHistoryArgs(kind='energy', hours=True) -> hours=1.0
  CreateScheduleArgs(..., temperature_c=True) -> temperature_c=1.0
  ```
  Pydantic v2 未启用 strict 时把 `bool` 当作 int 强转成 float（`True→1.0`），也把 `"false"`/`0` 转成 bool。字段的 `ge/le` 对 `1.0` 合法，因此进入业务逻辑。
- **Failure scenario**: 模型输出 `{"target": "air_valve_1_setpoint", "percent": true}`（JSON 类型错误，provider 未启用 strict tools 时可能发生；`ProviderConfig.strict_tools` 默认 `False`），系统把它解释成 1% 并下发写入，而不是返回参数不合法让模型纠正。`set_temperature` 传 `true` 变成 1.0℃（可能被量程拒绝，但若某点量程含 1℃ 就会被写入）。`set_switch` 传 `"off"` 也被接受为关。
- **Suggested fix**: 对参数模型启用严格类型（如 `model_config = ConfigDict(strict=True)`，或对数值字段用 `StrictFloat`/`StrictInt`、开关字段用 `StrictBool`），或在 `SetSwitchArgs`/`SetLevelArgs`/`SetTemperatureArgs`/`CreateScheduleArgs`/`QueryHistoryArgs` 加 `field_validator(..., mode="before")` 拒绝 `bool` 作为数值。注意 `SetTemperatureArgs`/`CreateScheduleArgs` 已有 `allow_inf_nan=False`，可一并改为 strict 模型。
- **Tests**: 在 `tests/test_review_medium_server_skills.py` 或 `tests/test_agent.py` 增加：工具调用参数 `percent: true`、`temperature_c: true`、`on: "off"` 应被 `model_validate` 拒绝（`ValidationError`）并作为 `is_error` tool_result 回灌，而不是执行写入。

---

### [LOW] `--no-verify` 通过公共父解析器暴露给所有子命令，但在 `stop` / `serve` / `selftest` / `devices` / `read` / `audit` / `policy check` / `schedule` / `models` 中被静默忽略
- **File**: `src/switchboard/cli.py:70-80`（公共父解析器）、`119, 122, 156, 164, 182, 184, 190`；对比 `_prepare:251-257`、`_stop:332`、`_selftest:562`、`_serve:806`
- **Category**: api-contract
- **Confidence**: high
- **Evidence**: `common` 把 `--no-verify` 加到 `devices/read/set/stop/audit/policy check/schedule */selftest/chat/models/serve` 所有子命令上，帮助文案写“跳过写后回读校验（不推荐；回执为 unverified，set 退出码 1）”。但只有 `_prepare()`（被 `devices/read/set/chat` 调用）把它传给 `build_runtime(verify_readback=...)`；`_stop` 固定 `build_runtime(args.config, verify_readback=True)`（有意保留，符合约束），`_selftest` 固定默认 `verify_readback=True`，`_serve` 直接 `build_runtime(args.config)` 也是默认 `True`。这些命令接受 `--no-verify` 却不生效、也不报错。
- **Failure scenario**: 现场人员对 `serve` 执行 `switchboard serve --no-verify`，以为回读校验被关闭（或误以为生效），实际仍开启；对 `stop` 执行 `--no-verify` 时帮助说“跳过回读”，实际仍回读。两种都是参数与文档不一致，脚本可能据此做出错误假设。
- **Suggested fix**: 把 `--no-verify` 从 `common` 中移除，只挂到确实支持它的 `set`/`chat`（或 `read` 不需要），并在 `_stop`/`_selftest`/`_serve` 的解析器上不声明该选项，或声明后若传入明确报错“该命令不支持 --no-verify”。同时把 `_common` 里的帮助文案改成只描述 `set` 的语义。
- **Tests**: 增加 CLI 解析测试：`switchboard stop --no-verify` / `switchboard serve --no-verify` 要么被 argparse 拒绝（SystemExit 2），要么输出明确的“不支持”错误；文档与实际行为一致。

---

### [LOW] CLI 在启动运行时（连接/预热设备）之后才校验设备、点位与参数值；异常路径也没有 `try/finally` 调用 `rt.stop()`
- **File**: `src/switchboard/cli.py:265-299, 329-350, 562-682`；`_prepare` 在 `251-257`
- **Category**: reliability
- **Confidence**: high
- **Evidence**:
  ```python
  # cli.py:265-269
  async def _devices(args):
      rt = await _prepare(args)          # 连接所有设备并 prewarm 全部点
      print(rt.registry.describe())
      await rt.stop()
  # cli.py:296-299
  rt = await _prepare(args, prewarm=not args.dry_run)
  device = rt.registry.get(args.device)  # 未知设备才在这里抛 ProfileError
  spec = device.spec(args.point)
  value = _parse_value(args.value, spec)
  ```
  这些函数都没有 `try/finally: await rt.stop()`；`main()` 捕获 `ProfileError` 后直接返回 2，跳过 `rt.stop()`（poller 任务/审计 writer/设备连接只在 `asyncio.run` 收尾或 GC 时处理）。`_stop` 同样在 `rt.start(prewarm=False)` 之后才解析 `args.device`。
- **Failure scenario**: ① 在含慢/离线 TCP 设备的配置上执行 `switchboard devices`（本应只读本地档案），会先 `connect_all()` 并投 15s 预算预热全部点，现场离线时命令白等；② `switchboard set typo pt 1 --config config` 会先连接并预热全部设备（最多 15s + 设备超时），再做 `registry.get` 报“配置错误”，且不调用 `rt.stop()`；在进程内测试/嵌入调用中留下未停止的后台 poller 与审计 writer（队列中若有记录可能未刷盘）。
- **Suggested fix**: `_devices` 只需 `build_runtime` 后 `registry.describe()`，无需 `start()`；`_read/_set` 在 `_prepare` 之前用 `rt = build_runtime(...)` 校验 `args.device`/`args.point` 并解析 `_parse_value`，合法后再 `await rt.start(...)`；`_stop` 先校验 `args.device`（见前一条）。所有启动运行时的命令用 `try/finally` 包住 `await rt.stop()`。
- **Tests**: 在 `tests/test_cli_dry_run.py`（或新 CLI 测试）中：用 `factory` 计数/慢连接 mock 断言 `devices` 不调用 `connect`；断言 `switchboard set 不存在设备 ...` 不触发任何设备连接/读取，且 `Runtime.stop` 被调用（可用 monkeypatch 观察）。

---

### [LOW] CLI `set --confirm` 对数值 token 的整数/浮点写法敏感：`50` 与 `50.0` 指纹不同，同一数值的确认 token 会被拒绝
- **File**: `src/switchboard/cli.py:832-847`（`_parse_value`）；`src/switchboard/models.py:205-207`（`fingerprint`）；`src/switchboard/policy/engine.py:637-662`
- **Category**: api-contract
- **Confidence**: high
- **Evidence**:
  ```python
  # cli.py:841-842
  text = raw.strip()
  value = int(text) if text.lstrip("-").isdigit() else float(text)
  # models.py:205-207
  def fingerprint(self) -> str:
      return f"{self.device_id}|{self.point}|{self.value!r}"
  ```
  `"50"` 解析成 `int(50)`（`repr` 为 `50`），`"50.0"` 解析成 `float(50.0)`（`repr` 为 `50.0`）。确认 token 签名绑定 `command.fingerprint()`，于是数值相等的两种写法生成不同指纹；`_parse_value` 也不按 `spec.dtype` 归一化（例如 `uint16` 点写 `50` 与 `50.0` 编码完全相同）。
- **Failure scenario**: 原待确认操作（例如由 `set_level`/`set_temperature` 技能产生，值为 `round(...)` 的 float `26.0`；或 CLI 首次用 `50.0` 触发确认）在设置 `SWITCHBOARD_CONFIRM_SECRET` 后由另一进程确认。运维按提示执行 `switchboard set fresh_air_plant fresh_air_unit_1_temp_setpoint 26 --confirm <token>`，因为 typo/习惯把 `26.0` 写成 `26`，解析成 int 26 → 指纹 `26` vs `26.0` 不一致 → `rejected confirm_token`，提示“token 无效、已过期或已使用”，难以排查。
- **Suggested fix**: 按 `PointSpec.dtype` 归一化数值类型（整型 dtype 用 `int`，float32 用 `float`），或在 `DeviceCommand.fingerprint()` 对数值使用规范化格式（例如整数值 float 统一为 `int`，或 `repr(float(value))` 统一），保证 `26` 与 `26.0` 指纹一致；同时测试 token 跨写法确认。
- **Tests**: 构造 `PointSpec`（uint16，scale 0.1）确认流程：用 `DeviceCommand(value=26.0)` 签发 token，再用 `_parse_value("26", spec)` 构造的 `DeviceCommand` 调 `gateway.confirm`，断言 `APPLIED`（当前会 `REJECTED`）；再加 `"26.0"` 与 `"26"` 双向。

---

### [LOW] `EmergencyStopSkill` 对未知 `device_id` 抛出 `ProfileError` 而不是返回 `SkillResult.failure`，且 actor 硬编码为 `"estop"` 丢失调用方身份
- **File**: `src/switchboard/skills/builtin/emergency.py:42-50`
- **Category**: api-contract
- **Confidence**: high
- **Evidence**:
  ```python
  # emergency.py:44-48
  receipts = await ctx.gateway.emergency_stop(
      device_id=args.device_id,
      actor="estop",
      reason=args.reason,
  )
  ```
  `gateway.emergency_stop` 对未知 `device_id` 调用 `self._registry.get(device_id)` 抛 `ProfileError`（且先置位闩锁，见前文）；`EmergencyStopSkill.run` 没有捕获，违反 `docs/skill-spec.md`“业务失败用 `SkillResult(ok=False)` 表达，不抛异常”，也忽略 `ctx.actor`（CLI/HTTP/scheduler 来源无法从审计区分）。
- **Failure scenario**: 确定性入口或测试用 `EmergencyStopSkill().run(EmergencyStopArgs(device_id="typo"), ctx)`：`ProfileError` 穿透 `run()`，调用方拿到异常而不是带 `ok=False` 的 `SkillResult`；即使正常调用，审计 actor 永远是 `estop`，与 `ctx.actor`（如 `agent:...`/`cli-estop`）不一致。
- **Suggested fix**: 在 `run()` 开头校验 `args.device_id`（`ctx.catalog` 包含性/`device()`），未命中返回 `SkillResult.failure(...)`；`actor` 改用 `ctx.actor or "estop"`（或显式参数保留确定性入口标识）。若沿用 gateway 的 `ProfileError`，至少在此处 `except ProfileError as exc: return SkillResult.failure(str(exc))`。
- **Tests**: 增加 `EmergencyStopSkill` 未知 `device_id` 用例断言返回 `SkillResult(ok=False)` 且不抛异常；正常急停断言审计回执 actor 为传入的 `ctx.actor`。

---

### [LOW] CLI `schedule` 子命令只捕获 `SwitchboardError`，调度库 SQLite 错误会变成未处理 traceback
- **File**: `src/switchboard/cli.py:501-530`（`except SwitchboardError` 528）；`src/switchboard/scheduling/store.py:272-284`（`_connect` 直接抛 `sqlite3.Error`）
- **Category**: reliability
- **Confidence**: medium
- **Evidence**: `ScheduleStore._connect()` 的 `sqlite3.connect`/`execute`/`commit` 没有像 `HistoryDatabase.connect` 那样把 `sqlite3.Error` 包装成业务异常；`_schedule` 只写 `except SwitchboardError as exc: print("操作失败..."); return 1`。`main()` 的异常处理（`cli.py:204-214`）也只捕获 `ProfileError/PolicyConfigError/SettingsError/SwitchboardError`，不包含 `sqlite3.Error`/`OSError`。
- **Failure scenario**: `schedules.db` 被另一进程长时间锁住（`approve_task` 的 `BEGIN IMMEDIATE` 超过 `busy_timeout`）、文件损坏或权限拒绝时，`switchboard schedule approve <id>` 抛出 `sqlite3.OperationalError: database is locked` 的完整 traceback 而非可读的“操作失败”信息；退出码由 Python 默认决定（1），但 stderr 不是受控运维输出。
- **Suggested fix**: 在 `_schedule` 的异常处理中增加 `sqlite3.Error`/`OSError` 到“操作失败”分支（或让 `ScheduleStore._connect` 统一把 sqlite 异常转成 `ScheduleError`）；确保 `rt.audit` 等资源不会在异常路径泄露。
- **Tests**: monkeypatch `ScheduleStore.approve_task` 抛 `sqlite3.OperationalError("database is locked")`，调用 `cli.main(["schedule","approve",...])`，断言返回 1、stderr 含“操作失败”、stdout/stderr 无 `Traceback`。

---

## 测试覆盖缺口（汇总）

- `tests/test_cli_dry_run.py` 只覆盖了健康 mock 设备下的 allow/deny/confirm；没有覆盖“目标点读失败/越界（`device_state`）”与“预演与真实写入一致”的对照，也没有 `--dry-run` 不写审计/不写文件打开副作用的严格断言。
- `tests/test_cli_policy.py` 没有覆盖 `policy.yaml` 缺失、`scenes.yaml`/`signals.yaml` 非法、`policy check` 与 `Runtime._load_policy_for_reload` 语义一致性的用例。
- `tests/test_schedules.py` 没有覆盖 `create_schedule(skill="set_level")` 对 °C/无量程点的创建期拒绝；没有覆盖 `schedule approve/cancel` 审计降级时的退出码；也没有并发急停与 approve 的竞态测试；摘要中的下一次执行时间只断言存在，没有断言时区表达。
- `tests/test_scene.py` 没有覆盖 percent 步骤落在非 `%`/无量程数值点上的拒绝；`validate_scenes` 只测了缺信号，未测类型/量程不匹配。
- `tests/test_history.py` 没有覆盖 `query_history(kind="sessions", hours=...)` 的时间窗过滤；没有验证 Skill 内 SQLite 调用不阻塞事件循环。
- `tests/test_review_medium_server_skills.py` 覆盖了 `set_level` 拒绝非 `%`、`read_meter` 数量上限等，但没有覆盖参数非严格类型强转（`percent: true` / `on: "off"`）。
