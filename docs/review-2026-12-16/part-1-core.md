# Code Review Part 1 — Core (gateway / estop_state / models / secrets / errors / config / settings)

Reviewed: `src/switchboard/gateway.py`, `estop_state.py`, `models.py`, `secrets.py`, `errors.py`, `config.py`, `settings.py`, and the listed core/security tests. Read-only review; findings ordered by severity.

---

### [HIGH] emergency_stop resolves target devices after latching; one unknown id aborts the whole stop
- **File**: src/switchboard/gateway.py:639-647 (also 642-643, 645, 649-675)
- **Category**: safety
- **Confidence**: high
- **Evidence**:
  ```python
  self._latch_estop(now, actor=actor, reason=reason)

  if devices is not None:
      targets = [self._registry.get(item) for item in devices]
  elif device_id is not None:
      targets = [self._registry.get(device_id)]
  ```
  `DeviceRegistry.get()` raises `ProfileError` for an unknown id (devices/registry.py:61-66). The list comprehension raises before any `DeviceCommand` is constructed; `_latch_estop` has already set the local/shared latch and run `_estop_hook` (revoking task grants). `devices=[]` also latches/revokes and then returns `[]` with no hardware writes and no audit receipt.
- **Failure scenario**:
  1. `await gateway.emergency_stop(devices=["board", "typo"])` -> `ProfileError` from `"typo"`; the valid `"board"` device is never stopped even though the estop latch is now set and grants are revoked.
  2. `switchboard stop --device typo` -> build_runtime succeeds, `_latch_estop` latches the shared estop DB and revokes approved tasks, then `ProfileError` exits with code 2; zero stop frames were sent.
  3. `hardware_check.py --estop --device <unknown>` would also reach this only after earlier reads; direct API use with a mixed device list is not protected by that earlier loop.
- **Suggested fix**: Resolve/iterate targets defensively inside `emergency_stop`: catch `ProfileError` per device id and record a failed/rejected receipt (or at least skip it), never abort the remaining targets. Resolve target list before building commands (latch may stay first for safety). Treat an empty `devices` sequence explicitly (reject as invalid argument or emit a visible audit event) instead of silently returning `[]`.
- **Tests**: Add a test that `emergency_stop(devices=["board", "missing"])` still writes every writable point on `board` and returns a non-ok receipt for `"missing"`; add a test for `devices=[]`; add CLI test that `stop --device missing` reports the failure and leaves an audit record (if stop is attempted).

---

### [HIGH] Batch decisions are evaluated once against a pre-batch snapshot; interlock can be violated mid-batch
- **File**: src/switchboard/gateway.py:452-459 and 498-513 (shadow update after each write at 850-853)
- **Category**: safety
- **Confidence**: high
- **Evidence**:
  ```python
  ctx = PolicyContext(
      snapshot=self._shadow.snapshot(self._staleness),
      last_writes=dict(self._last_writes),
      risk=risk,
      batch_size=len(commands),
      emergency=emergency,
  )
  decisions = self._policy.evaluate_batch(commands, ctx)
  ...
  for command, decision in zip(commands, final_decisions, strict=True):
      if not emergency and (self.halted or self.estop_generation != epoch):
          ...
      receipts.append(await self._execute(command, decision, emergency=emergency, epoch=epoch))
  ```
  `_execute` calls `self._shadow.update(readback)` (line 853) after each write, but the loop never re-evaluates the remaining decisions against the updated shadow (nor re-runs interlock/device_state/range checks). `_run_batch` only rechecks `halted`/estop generation per command.
- **Failure scenario**: Policy has interlock "when `board.r1 == True`, deny `board.r2`". Initial shadow/transport has `r1=False, r2=False`. A single `write_many([DeviceCommand(r1=True), DeviceCommand(r2=True)])` evaluates both commands against the pre-batch snapshot (interlock not triggered) -> both ALLOW; the first write sets `r1=True`; the second writes `r2=True` without ever re-evaluating the interlock. The final hardware state `r1=True, r2=True` is exactly the state the interlock forbids. The same gap exists for state changes by the poller/another master between evaluation and later commands in a long batch.
- **Suggested fix**: Before executing each command after the first (or before every command), re-evaluate it against a fresh `self._shadow.snapshot(self._staleness)` while keeping the original batch `risk` and `batch_size=len(commands)` (and keeping grant/confirm semantics consistent: only skip confirm when a still-valid grant covers it). If the fresh decision is DENY/CONFIRM (or no longer allowed under the original grant), return a rejected receipt for that command and continue/abort per batch semantics. Alternatively document batch atomicity only if hardware-level enforcement exists, which it does not here.
- **Tests**: Add a test with `interlock_config`-style rule `r1 -> deny r2`; call `write_many` with `[r1=True, r2=True]` and assert the second receipt is rejected/`r2` is not written; add a test where a poller/shadow update between commands changes a condition point and the later command is denied.

---

### [HIGH] Rejected confirm() receipt leaks a fresh executable confirm token, bypassing a newly added confirm rule
- **File**: src/switchboard/gateway.py:568-596 (policy token creation in src/switchboard/policy/engine.py:594-613)
- **Category**: security
- **Confidence**: high (verified by running the sequence below)
- **Evidence**:
  ```python
  recheck = self._policy.evaluate(
      command, ctx, ignore_confirm_rule=info.rule_id
  )
  if recheck.verdict is not PolicyVerdict.ALLOW:
      ...
      receipt = CommandReceipt(
          ...
          decision=recheck,
          ...
      )
      return self._record(command, receipt)
  ```
  When `recheck.verdict` is `CONFIRM` (e.g., a newly added `require_confirm` rule), `_policy.evaluate` mints a normal `purpose="confirm"` token and stores it in `recheck.confirm_token`. That decision is attached to the returned `REJECTED` receipt without stripping the token. (`engine.py:607-613` mints via `make_token(..., purpose="confirm")`.)
- **Failure scenario** (reproduced):
  1. Policy has `CF-r1`; `write(cmd r1=True)` returns `CONFIRM_PENDING` with token `T1`.
  2. Hot reload replaces `CF-r1` with `CF-new` (same target).
  3. `confirm(cmd, T1)` returns `REJECTED` with `decision.rule_id == "CF-new"` **and `decision.confirm_token == T2` (non-empty, valid)**.
  4. Calling `confirm(cmd, T2)` returns `APPLIED` — the newly added confirm rule is bypassed with two gateway calls, contrary to the C4 contract ("策略热更新新增的确认规则会让旧 token 返回 rejected"). The HTTP `/api/confirm` serializer currently strips `confirm_token`, but direct gateway/library callers and `scripts/hardware_check.py` (dumps `receipt.model_dump(mode="json")` into its report, including `decision.confirm_token`) receive it.
- **Suggested fix**: Strip the token before building any rejection receipt, e.g. `if recheck.confirm_token is not None: recheck = recheck.model_copy(update={"confirm_token": None})`, or add an engine flag to evaluate without minting on recheck. Also strip tokens from `hardware_check` receipt dumps for non-`CONFIRM_PENDING` statuses.
- **Tests**: Add a test asserting the rejected receipt from a new-confirm-rule recheck has `decision.confirm_token is None`, and that calling `confirm()` with any token extracted from it fails; existing `test_confirm_cannot_bypass_a_newly_added_confirm_rule` only checks the first rejection.

---

### [HIGH] Cross-process estop latch and task revocation are silently absent when scheduler is disabled or its store fails
- **File**: src/switchboard/config.py:640-665 (and default in src/switchboard/settings.py:202)
- **Category**: safety
- **Confidence**: high
- **Evidence**:
  ```python
  scheduler_store: ScheduleStore | None = None
  scheduler_settings = runtime_settings.scheduler
  if scheduler_settings.enabled:
      ...
      try:
          scheduler_store = ScheduleStore(...)
          estop_state = SqliteEstopState(schedule_path.parent / "estop_state.db")
          gateway.set_estop_state(estop_state)
          gateway.set_estop_hook(_estop_hook(scheduler_store))
          gateway.set_grant_verifier(scheduler_store.get_write_grant)
          gateway.set_grant_generation_provider(
              _schedule_estop_generation_reader(schedule_path)
          )
      except Exception as exc:
          logger.warning("定时任务存储不可用，已降级为关闭：%s", exc)
          scheduler_store = None
  ```
  `SqliteEstopState` and the estop hook are created only inside the scheduler-enabled branch and inside the same `try` as `ScheduleStore`. `SchedulerSettings.enabled` defaults to `False` (settings.py:202); `runtime.yaml` (or a missing `runtime.yaml`) without `scheduler.enabled: true` therefore uses only `InMemoryEstopState`. Also, any `ScheduleStore` constructor failure (e.g., locked/corrupt `schedules.db`) skips setting `SqliteEstopState` even if `estop_state.db` is healthy.
- **Failure scenario**: Run `switchboard serve` with `scheduler: {enabled: false}` in `runtime.yaml` (a valid setting, or when `runtime.yaml` is absent). Run `switchboard stop` from a separate process: its `emergency_stop()` latches its own in-memory state and writes outputs false, but the running `serve` process still sees `gateway.halted == False` because it has no shared estop state. `serve` then accepts a normal write (chat/agent/scene) and re-energizes an output immediately after the CLI estop. This directly violates the module contract in `estop_state.py:3-9` and the "急停后普通写入一律拒绝" invariant.
- **Suggested fix**: Construct and inject `SqliteEstopState` independently of `scheduler.enabled` and independently of `ScheduleStore` success (dedicated path under the runtime/config directory or a new runtime setting; set `gateway.set_estop_state(...)` before the scheduler `try`). Register hook/verifier/generation provider separately when `scheduler_store` exists; if `SqliteEstopState` init fails, log a distinct high-visibility warning. Update `selftest` isolation test to explicitly disable/skip shared estop injection, or point selftest at a temp path.
- **Tests**: Add a test building a runtime with scheduler disabled and asserting two processes/gateways configured with the same estop-state path share `halted`; add a test where `ScheduleStore` init raises and `gateway._shared_estop` is still configured; adjust `test_selftest_does_not_touch_shared_estop_or_schedule_state` for the new path policy.

---

### [MEDIUM] Emergency stop retries connect per point on an offline device and aborts the whole batch on non-TransportError connect failures
- **File**: src/switchboard/gateway.py:790-799 (loop at 499-513)
- **Category**: safety
- **Confidence**: high
- **Evidence**:
  ```python
  if not device.connected:
      if not emergency:
          return self._failed(command, device, "设备未连接", decision)
      # 急停尽力下发：若连接还没建立，先补一次连接。
      try:
          await device.connect()
      except TransportError as exc:
          return self._failed(
              command, device, f"设备未连接: {exc}", decision, emergency=emergency
          )
  ```
  `_run_batch` iterates commands serially grouped by device (`_registry.all()` is sorted by id). For an offline device (`connected == False`), every writable point calls `device.connect()` again; each failed connect can consume `timeout_s` (plus transport connect overhead). Only `TransportError` is caught: `ModbusRtuTransport.connect()` calls `_attach()`, which can raise `ProfileError` (modbus_rtu.py:178-185, pool conflict), and other unexpected exceptions propagate out of `_execute`, skipping all remaining points and devices.
- **Failure scenario**: A multi-point Modbus TCP device that is offline (`connected=False`, `timeout_s=1.0`, 10 writable points) sorts before another healthy device. `emergency_stop()` attempts `connect()` 10 times sequentially (~10 s, or more with OS connect timeouts) before sending the first stop frame to the healthy device. If `connect()` raises `ProfileError`/`OSError` instead of a `TransportError`, the entire emergency batch aborts after the latch is set, leaving all subsequent devices unstopped.
- **Suggested fix**: Track per-device connection failure within the emergency batch and immediately return `FAILED` receipts for remaining points on a device whose connect attempt failed (at most one connect attempt per device per estop). Catch `Exception` around emergency `device.connect()` (log and convert to FAILED receipt) so one device can never abort the rest. Optionally issue per-device emergency batches concurrently while still serializing hardware frames.
- **Tests**: Use a fake transport whose `connect()` sleeps/raises (including a `ProfileError`); assert `emergency_stop` calls `connect` at most once per device, still writes the second device's points, and returns FAILED receipts rather than raising.

---

### [MEDIUM] Emergency point whose command cannot be constructed is silently skipped with no receipt or audit record
- **File**: src/switchboard/gateway.py:649-673
- **Category**: safety
- **Confidence**: high
- **Evidence**:
  ```python
  for device in targets:
      for spec in device.profile.writable_points():
          if not spec.emergency_stop:
              continue
          try:
              commands.append(DeviceCommand(... value=spec.emergency_safe_value ...))
          except Exception as exc:
              logger.error("急停命令构造失败，跳过 %s.%s：%s", device.id, spec.name, exc)
  if not commands:
      return []
  ```
  A per-point failure is logged only; no `CommandReceipt` is appended and no audit record is written for that point. `emergency_stop` returns only receipts for successfully constructed commands. Existing `test_emergency_stop_isolates_bad_point` confirms this: it poisons `r1` and asserts `r2`/`dim` are present, but `r1` is simply absent from receipts and all returned receipts are `APPLIED`.
- **Failure scenario**: A writable point's `emergency_safe_value` fails `DeviceCommand` validation (non-finite value, wrong type, future property bug, plugin/custom spec). `GET /api/estop` returns only the other receipts with `APPLIED`; the UI reports "N 个回路断开" counting only returned receipts; no audit record shows the point was not stopped. The load stays energized while the operator sees an apparently complete stop.
- **Suggested fix**: For every skipped point, emit a `CommandReceipt(status=FAILED or REJECTED, emergency=True, detail=...)` and record it through the audit path (e.g., construct a minimal command with a safe scalar or add an audit-event/receipt recorder for command-less failures). Include the skipped point in the server/CLI failure counts.
- **Tests**: Extend `test_emergency_stop_isolates_bad_point` to assert the poisoned point appears in receipts with a non-ok status and has an audit record; also assert `len(receipts) == number of writable emergency points`.

---

### [MEDIUM] Default emergency value 0 is out of range for negative-only analog points, so emergency stop rejects the point
- **File**: src/switchboard/gateway.py:654-663 (interacts with src/switchboard/devices/profile.py:224-234 and policy/engine.py:501-531)
- **Category**: safety
- **Confidence**: high (verified with `PointSpec(kind=holding_register, dtype=int16, max_value=-5)`)
- **Evidence**: `PointSpec.emergency_safe_value` returns `min_value if min_value is not None else 0` for non-bit points. `PointSpec._check_consistency` validates an explicit `emergency_value` against range/representability, but does not validate this implicit fallback. `emergency_stop` builds `DeviceCommand(value=spec.emergency_safe_value)`; the emergency policy path still runs `spec.check_range(float(command.value))` and returns `DENY("range", ...)` for `0 > max_value`.
- **Failure scenario**: Valid profile for a signed analog setpoint: `kind: holding_register`, `dtype: int16` (or `float32`), `max_value: -5`, no `min_value`, no explicit `emergency_value`. `spec.emergency_safe_value == 0`. `emergency_stop()` sends the command through `PolicyEngine._evaluate`, which rejects it with range DENY; `_execute` records `REJECTED`, and the output is never driven to a safe value. The stop appears in receipts as rejected, but the point is left at its current value during an emergency.
- **Suggested fix**: Validate the implicit default at profile load (require an explicit `emergency_value` when the fallback `0`/`min_value` fails `check_range` and `_check_raw_representable`), or make the fallback choose `min_value`, else `max_value` (when 0 is out of range), else 0. Alternatively, in emergency command construction choose a representable in-range value and log a load-time/profile error when none exists.
- **Tests**: Add a profile-validation test for `max_value < 0` with no `emergency_value` (expect either rejection at load or a validated safe fallback); add an `emergency_stop()` test asserting the point is actually driven to e.g. `max_value`/explicit safe value rather than `REJECTED`.

---

### [MEDIUM] Unverified writes (timeout / readback failure) leave the pre-write GOOD reading fresh in shadow
- **File**: src/switchboard/gateway.py:781-788, 815-838, 850-891
- **Category**: safety
- **Confidence**: medium
- **Evidence**: On `TransportTimeout` (lines 815-834) the code returns `UNVERIFIED` without touching shadow. On readback exception (lines 875-881) it sets `final/verified/readback_failed` but also does not update or invalidate shadow. By contrast, the `verify_readback=False` branch (lines 882-891) explicitly marks the existing reading `Quality.STALE`. If the point had no shadow entry, the pre-read at 781-788 writes the pre-write value with a fresh `read_mono` and `Quality.GOOD` immediately before the write.
- **Failure scenario**: In `pull` mode (no background poller), a writable point is also an interlock condition (`when tank.level above 50, deny valve`). A write to `tank.level` succeeds (hardware becomes 60) but the readback raises `TransportError`, or the write times out after the frame was sent. Shadow still holds the pre-write reading `40` with `Quality.GOOD` and a fresh timestamp. A subsequent write to `valve` within `stale_after` (default 5 s) sees the interlock condition as fresh GOOD 40 and allows the valve, whereas the actual level may be 60. `PolicyEngine._evaluate` treats only `Quality.ERROR` as device_state denial (snapshot's STALE is not checked in step 4), so only the interlock's stale handling protects it once `stale_after` elapses.
- **Suggested fix**: On `TransportTimeout` and readback failure/untrusted readback, mark the point's shadow reading as `STALE` (or an explicit unknown/error quality) while preserving the old value/timestamp for diagnostics, mirroring the `--no-verify` branch. This ensures the interlock's fail-closed path applies immediately.
- **Tests**: Extend `test_readback_failure_is_unverified` to assert `gateway.shadow.get("board","r1").quality is Quality.STALE` (or not GOOD); add an interlock test where readback fails after writing the condition point and the next protected write is denied.

---

### [MEDIUM] Task-grant revocation is skipped if the estop hook fails; grants remain valid after reset_estop
- **File**: src/switchboard/gateway.py:677-690 and 210-235; src/switchboard/config.py:660-662
- **Category**: safety
- **Confidence**: medium
- **Evidence**:
  ```python
  if self._estop_hook is not None:
      try:
          self._estop_hook(actor, reason)
      except Exception:  # noqa: BLE001 - 授权清理失败不能阻止硬件急停
          logger.exception("急停后置钩子执行失败（任务授权可能未作废）")
  ```
  `_valid_grant` with `_grant_generation_provider` set compares `grant.estop_generation` only to the schedule-store generation read by the provider (lines 226-232); it does not consult the separate `SqliteEstopState` generation. If `store.register_estop()` fails (locked/corrupt schedules DB while estop_state.db latch succeeds), the schedule generation does not advance, the task remains `APPROVED`, and `get_write_grant` keeps returning it. After `reset_estop()`, `_write_many` no longer sees `halted`, so the stale grant is accepted and confirmation is skipped. The scheduler's `require_reapproval_for_all` during halted only runs if the scheduler loop is present and its DB is writable.
- **Failure scenario**: `schedules.db` is temporarily locked/failing when `emergency_stop()` runs. `_latch_estop` latches shared estop and logs "任务授权可能未作废"; the hook raises. Operator resets estop. A previously approved scheduled task fires with its old `grant_id`: `_valid_grant` accepts it (policy hash unchanged, schedule generation unchanged, approval still APPROVED, not expired) and executes a write that the estop should have invalidated.
- **Suggested fix**: Record hook failure state on the gateway (e.g., `_grants_must_reapprove = True`) and have `_valid_grant` return `None` while set; retry the hook on `reset_estop()` and only clear the flag when it succeeds. Alternatively require both the estop-state generation and schedule generation to be consistent with the grant / refuse reset until grants are revoked.
- **Tests**: Monkeypatch `_estop_hook` to raise, run `emergency_stop()`, `reset_estop()`, then attempt a write with a valid `WriteGrant`; assert the write is not auto-approved/executed with the old grant. Also test the hook failure combined with `get_write_grant` still returning the task.

---

### [MEDIUM] Synchronous SQLite access with 5–10 s busy timeouts runs on the asyncio event loop (estop, snapshot, grants, CLI build)
- **File**: src/switchboard/gateway.py:162-185, 210-235, 677-690 (called from async methods at 411-431, 499-513, 806-808, 944-950); src/switchboard/estop_state.py:97-102; src/switchboard/config.py:555-575, 648-653
- **Category**: reliability
- **Confidence**: high
- **Evidence**: `CommandGateway.halted` / `estop_generation` call `_estop_snapshot()`, which synchronously calls `SqliteEstopState.snapshot()` (new connection, `PRAGMA busy_timeout = 5000` per call). `_latch_estop` synchronously calls `shared.latch()` and `_estop_hook()` (SQLite `BEGIN IMMEDIATE`), and `_valid_grant` synchronously calls the verifier and `_schedule_estop_generation_reader()` (new SQLite connections). `_run_batch` and `_execute` call `halted`/`estop_generation` multiple times per command. `ScheduleStore._connect()` uses `timeout=10.0` and is invoked in `build_runtime()` before `switchboard stop` can create the gateway/start the estop. All of these are blocking IO inside `async def` paths.
- **Failure scenario**: Another process holds a write transaction on `estop_state.db` or `schedules.db` (e.g., scheduler approval/estop/heartbeat under Windows file contention, antivirus, slow disk). In `serve`, an incoming `POST /api/estop` or a normal batch blocks the event loop in `sqlite3` for up to 5 s (per snapshot/hook), stalling all other HTTP/SSE tasks and delaying the estop dispatch itself. `switchboard stop` can block up to ~10 s in `build_runtime()` -> `ScheduleStore.__init__` before issuing a single stop frame.
- **Suggested fix**: Keep the synchronous low-latency contract for the local latch only; set local latch synchronously, then offload shared `latch()`/hook/grant lookups to `asyncio.to_thread` where the ordering permits (or keep an in-memory cached snapshot refreshed before critical checks). Reduce busy timeouts for estop-path reads; avoid per-command SQLite connections (cache snapshot per batch). For `switchboard stop`, construct an estop-only runtime that does not initialize `ScheduleStore` synchronously before hardware commands (or initialize it after/parallel with estop).
- **Tests**: Add a test using a fake `EstopState` whose `snapshot()` sleeps or counts calls to verify `_write_many`/`_execute` does not perform per-command blocking reads on the event loop (e.g., run `asyncio.sleep(0)` ticker concurrently and assert it is not starved), and a CLI stop test where `ScheduleStore` init raises/sleeps and stop still proceeds.

---

### [MEDIUM] DeviceCommand accepts unbounded Python ints; policy float conversion raises uncaught OverflowError
- **File**: src/switchboard/models.py:171-203 (validator lines 193-203; also src/switchboard/policy/engine.py:502-507; cli.py:832-847)
- **Category**: correctness
- **Confidence**: high (verified: `DeviceCommand(value=10**400)` validates, `gateway.write()` raises `OverflowError: int too large to convert to float`)
- **Evidence**:
  ```python
  @field_validator("value")
  @classmethod
  def _finite_value(cls, value: PointValue) -> PointValue:
      if isinstance(value, float) and not math.isfinite(value):
          raise ValueError(...)
      return value
  ```
  Only `float` is checked; an arbitrarily large `int` is accepted by Pydantic (`value: PointValue = bool | int | float`). `PolicyEngine._evaluate` line 505 then evaluates `math.isfinite(float(command.value))`, which raises `OverflowError` for `abs(int) > ~1.8e308` (not a `ProfileError`/`ValueError` caught anywhere in `evaluate_batch`, `_run_batch`, or `write`). `cli._parse_value` returns the result of `int(text)` with no upper bound, and `cli.main` only catches `SwitchboardError`/`ProfileError` etc., so the user sees a traceback.
- **Failure scenario**: `switchboard set board dim 999...9` (400 digits) or a library caller constructing `DeviceCommand(..., value=10**400)` calls `gateway.write()`; `PolicyEngine` raises `OverflowError`, escaping `CommandGateway.write()` without a `CommandReceipt` and without an audit record, violating the gateway contract "返回回执，不抛业务异常". `hardware_check.py --write DEVICE.POINT=<400 digits>` has the same path.
- **Suggested fix**: In `DeviceCommand._finite_value`, reject ints that cannot be represented as a finite float (or bound them to the maximum supported register width, e.g., 32-bit, since all register dtypes are <= 32 bits): attempt `float(value)`/`math.isfinite` and raise `ValueError` on `OverflowError`. Additionally, make `PolicyEngine._evaluate` catch `OverflowError` around `float(command.value)` and return a static DENY as defense in depth.
- **Tests**: Add model tests that `DeviceCommand(value=10**400)` raises `ValidationError`, a gateway test that such a command returns a `REJECTED` receipt with audit (or is rejected at validation), and a CLI test that a huge numeric argument exits non-zero without a traceback.

---

### [LOW] RuntimeSettings submodels lack `extra="forbid"` and finite-number validation
- **File**: src/switchboard/settings.py:149-248 (StateRefreshSettings/AuditSettings/HistorySettings/SchedulerSettings/ServerSettings/RuntimeSettings); src/switchboard/config.py:610
- **Category**: api-contract
- **Confidence**: high
- **Evidence**: Only `ProviderConfig` and `LLMConfig` set `ConfigDict(extra="forbid")`. `RuntimeSettings` and its nested models are default Pydantic models: unknown YAML keys are silently ignored, and numeric fields use only `gt`/`ge`/`le` constraints, which accept `float("inf")` (e.g., `AuditSettings.rotate_mb: float = Field(default=32.0, gt=0)`; `StateRefreshSettings.interval_s` `gt=0.05`; `ProviderConfig.timeout_s` `gt=0` outside this model). `config.build_runtime` line 610 does `rotate_bytes=int(audit_settings.rotate_mb * 1024 * 1024)`, which raises `OverflowError` for `inf` (YAML `.inf` parses to `float('inf')`).
- **Failure scenario**:
  1. `runtime.yaml` contains `audit: {rotate_mb: .inf}` (or another huge finite value): `load_runtime_settings` accepts it, then `build_runtime` raises `OverflowError` before any runtime/gateway exists; even `switchboard stop` fails to start.
  2. A typo such as `scheduler: {enabeld: true}` or `audit: {enabeld: false}` is silently ignored (defaults used), contradicting the "非法配置在装载期抛 SettingsError" contract. For `scheduler.enabled`, silently staying `False` also disables shared estop state (see finding above).
- **Suggested fix**: Add `model_config = ConfigDict(frozen=True, extra="forbid")` to `RuntimeSettings` and every nested settings model; add finite validators (`math.isfinite`) or `allow_inf_nan=False` to float fields (`rotate_mb`, `interval_s`, `sample_interval_s`, `timeout_s`, etc.).
- **Tests**: Add parameterized tests for unknown keys in `runtime.yaml` raising `SettingsError`, and `.inf`/`.nan` in `rotate_mb`/`interval_s`/`timeout_s` being rejected at load time.

---

### [LOW] reset_estop() is not serialized with an in-flight emergency_stop(); normal writes can interleave before the emergency batch finishes
- **File**: src/switchboard/gateway.py:619-675, 692-704
- **Category**: concurrency
- **Confidence**: medium
- **Evidence**: `reset_estop()` is a synchronous method that directly calls `self._local_estop.reset()`, clears `_local_fallback_halted`, and calls `self._shared_estop.reset()` without taking `_write_lock`, `_emergency_lock`, or checking whether an emergency batch is still dispatching. `emergency_stop()` latches synchronously and then awaits the serial emergency batch (`_run_batch` over every writable point).
- **Failure scenario**: An emergency stop over a slow bus takes several seconds. A second HTTP request `POST /api/resume` (or another process calling `reset` on the shared state) arrives while the emergency batch is still writing. The latch is cleared immediately. A normal write to `r1` then proceeds (it only needs to acquire `_hardware_lock` per write), lands after the emergency batch already wrote `r1=False`, and turns `r1` back on while the emergency batch is still working through remaining points. The final state includes an energized output during an "estop/resume" sequence.
- **Suggested fix**: Track whether an emergency batch is in progress (e.g., set a flag around `_run_batch` under `_emergency_lock`), and have `reset_estop()` (or the server resume endpoint) reject/defer until the emergency batch completes. Alternatively make `reset_estop` async and await `_emergency_lock`/an in-flight event before clearing the latch.
- **Tests**: Inject a slow `device._write_point`, start `emergency_stop()` as a task, call `reset_estop()` while it is in-flight, and assert normal writes are either rejected or ordered after the emergency batch completes; verify the final output state is the emergency-safe value.

---

### [LOW] Used-token pruning relies on wall clock; a clock rollback can revive a consumed confirm token
- **File**: src/switchboard/gateway.py:1002-1018
- **Category**: security
- **Confidence**: medium
- **Evidence**: `_mark_token_used` stores the token's wall-clock `expires`; `_prune_used_tokens` removes entries when `expires + _USED_TOKEN_GRACE_S <= utcnow().timestamp()`. `PolicyEngine.verify_token_details` checks `int(utcnow().timestamp()) >= expires` (engine.py:698). Both rely on wall clock, while other freshness logic in this codebase deliberately uses monotonic time to resist wall-clock steps.
- **Failure scenario**: After a token is used, the system clock steps forward past `expires + 300s` and a confirm attempt triggers `_prune_used_tokens()`, deleting the used entry. If the clock is then corrected backward to before the token's original `expires` (NTP/VM snapshot/manual correction), the signature and expiry check pass and the token is no longer in `_used_tokens`, allowing a replay. (Cross-process replay is already documented at lines 527-529 and is not claimed here as a new bug.)
- **Suggested fix**: Store a monotonic retention deadline (`time.monotonic() + max(expires - now_wall, 0) + grace`) alongside/ instead of wall expiry for pruning, so used entries survive clock rollbacks; keep the existing wall-clock expiry check for signed expiry. Optionally reject tokens whose `expires` is far in the future relative to `issued` during verification.
- **Tests**: Unit-test `_prune_used_tokens` / `_used_tokens` with a monkeypatched clock stepped forward then backward: assert a marked token is still rejected after rollback.

---

### [LOW] DeviceCommand's lax union silently coerces strings and booleans (e.g. "on"/"1"/"50") instead of rejecting wrong types
- **File**: src/switchboard/models.py:18, 171-203
- **Category**: api-contract
- **Confidence**: high (verified: `DeviceCommand(value="on")` -> `True`, `"0"` -> `False`, `"50"` -> `50`)
- **Evidence**: `PointValue = bool | int | float` with default Pydantic lax validation. The only custom validator (`_finite_value`) checks non-finite floats; it does not reject string/bool coercions. For example `DeviceCommand(device_id="d", point="p", value="on", actor="a")` validates with `value is True`; `"50"` becomes `int 50`. For bit points `"off"` becomes `False` and passes the policy static type check (`isinstance(value, bool)` is true after coercion).
- **Failure scenario**: A library/script caller (or a future API) passes a string from a config/CLI/JSON source where a bool/number was expected; instead of a validation error, the gateway writes `True`/`False`/`50` to hardware. This is mostly a robustness gap because current internal callers parse typed values, but it violates the documented `PointValue` contract ("bool 用于位点，int/float 用于寄存器点") and makes type mistakes silent.
- **Suggested fix**: Enable strict validation for `value` (e.g., `ConfigDict(strict=False)` plus `Aware`/custom `field_validator(mode="before")` rejecting `str`), or use `StrictBool | StrictInt | StrictFloat`-style union / `model_config = ConfigDict(strict=True)` only on this model's value, while allowing numeric int/float smart union as intended.
- **Tests**: Add tests asserting `DeviceCommand(value="on"/"1"/"50")` raises `ValidationError`, while `True`, `1`, `50.0` remain accepted (and bit/int type policy checks still behave as before).

---

### [LOW] Policy hot-reload is not serialized; a concurrent reload can overwrite a newer policy with an older snapshot
- **File**: src/switchboard/config.py:216-229, 231-251
- **Category**: concurrency
- **Confidence**: medium
- **Evidence**: `reload_policy_async` loads the file in a thread (`asyncio.to_thread(self._load_policy_for_reload)`), then after the thread returns applies it via `self._apply_policy(config, actor)` with no lock or version check. Two concurrent requests (or an edit between thread read and application) can complete out of order.
- **Failure scenario**: Request A starts loading `policy.yaml` v1 (slow disk/thread scheduling). An operator edits `policy.yaml` to v2 (e.g., adding an interlock or require_confirm rule). Request B loads v2 and applies it. Request A then returns and applies v1, silently rolling the active policy back to the older rule set. The hot-reload contract says new safety rules take effect and failures leave old policy untouched; this race can remove rules until the next reload.
- **Suggested fix**: Serialize reloads with an `asyncio.Lock` and/or read a file version (mtime/size/hash) in the worker and re-check it before applying (reject apply if the file changed after load). Make sure the failure-audit path still records the rejected reload.
- **Tests**: Add a test that starts two `reload_policy_async` calls with a barrier/monkeypatched loader returning v1 then v2 out of order; assert the final active policy is the latest/consistent one (or the stale apply is rejected).

---

### [LOW] DeviceCommand.fingerprint() uses `|` delimiter while device_id/point names are unrestricted; token binding can collide
- **File**: src/switchboard/models.py:205-207 (profile names validated only in src/switchboard/devices/profile.py:434-487)
- **Category**: security
- **Confidence**: medium
- **Evidence**:
  ```python
  def fingerprint(self) -> str:
      return f"{self.device_id}|{self.point}|{self.value!r}"
  ```
  Rule ids explicitly forbid `"."` and `"|"` because the token payload is pipe/period-delimited (policy/engine.py:95-106), but device ids and point names are arbitrary YAML keys with no such restriction (`DeviceProfile` only requires key == spec.name). Two distinct commands can produce the same fingerprint string: `device_id="a|b", point="c"` and `device_id="a", point="b|c"` both yield `"a|b|c|<value>"` for the same value. The token signature payload is `f"{command.fingerprint()}|{rule_id}|..."`, so a token issued for one command verifies for the other if rule/actor/reason/risk digests match.
- **Failure scenario**: A site config has device/point names containing `|` (unusual but not rejected). A confirm token issued for `a|b.c` (or `a` / `b|c`) can be replayed against the other point with the same `rule_id`/risk/actor/reason, because `verify_token_details` recomputes the payload from the collision string and the HMAC matches; the policy recheck then sees the other command, which may be a different writable point with different safety impact. Requires attacker to hold a token and matching metadata, so low likelihood, but it is a real weakening of token binding.
- **Suggested fix**: Reject `|` (and maybe `.`) in device ids and point names at profile load (consistent with RuleBase), or encode the fingerprint with an unambiguous serialization (e.g., JSON of the tuple or length-prefixed fields) instead of string concatenation.
- **Tests**: Add profile validation tests rejecting `|` if chosen; add a token unit test showing commands constructed with colliding delimiter names do not produce equal fingerprints/verifying tokens.

---

### [LOW] SqliteEstopState treats a missing state row as "not halted" (fail-open on state loss)
- **File**: src/switchboard/estop_state.py:126-134, 180-191
- **Category**: safety
- **Confidence**: medium
- **Evidence**:
  ```python
  row = conn.execute("SELECT ... FROM shared_estop_state WHERE id = 1").fetchone()
  return _row_to_snapshot(row)

  def _row_to_snapshot(row):
      if row is None:
          return EstopSnapshot()
  ```
  `_init_schema` inserts the singleton row once at construction, but `snapshot()` and `latch()` never re-create or verify it. If the row is deleted/corrupted, or the DB file is replaced by an empty/unrelated SQLite DB while the process is running (or free page corruption loses the row), `snapshot()` returns `halted=False, generation=0`, which is treated as "safe to write" by `_estop_snapshot`. `latch()` would then start generation again at 1, possibly colliding with `local.generation` logic.
- **Failure scenario**: Shared estop state row is lost (manual DB cleanup, file truncation, schema recreation by a different tool). The gateway's `halted` becomes false, normal writes are allowed even though an emergency stop may have been in effect; generations reset unseen. This is fail-open in a safety-critical state store.
- **Suggested fix**: In `snapshot()` (and `latch`/`reset`), if the row is `None`, raise `sqlite3.DatabaseError` or return `EstopSnapshot(halted=True, ...)` so the gateway's fail-closed wrapper (`_estop_snapshot` catches exceptions -> halted=True) applies; or lazily re-run `INSERT OR IGNORE` and treat missing row as corrupted. Prefer raising so corruption is not silently masked.
- **Tests**: Add a unit test that deletes the row from `shared_estop_state` and asserts `SqliteEstopState.snapshot()` does not report a safe/unhalted state (raises or returns halted=True), and gateway treats it as halted.

---

### [LOW] Runtime.start() cancellation/failure between connect and `_started=True` leaves resources open and stop() is a no-op
- **File**: src/switchboard/config.py:119-141, 169-178
- **Category**: reliability
- **Confidence**: medium
- **Evidence**: `start()` sets `self._started = True` only at the end (line 138), after `registry.connect_all()`, `audit.start()`, `_prewarm()`, and `poller.start()`. If any step raises a non-handled exception or the task is cancelled during `_prewarm()` (which can run up to 15 s) or `poller.start()`, `start()` unwinds with `_started` still `False`. `stop()` begins with `if not self._started: return`, so a caller's cleanup `await runtime.stop()` does nothing: devices remain connected, the audit writer task remains alive, and the poller may be running.
- **Failure scenario**: Server shutdown or a request cancellation cancels `runtime.start()` during prewarm (e.g., `asyncio.wait_for`/task cancellation on startup timeout). The `finally` block calls `await runtime.stop()`, which returns immediately because `_started` is False; transports are never closed, audit writer is not drained, and poller task can remain pending.
- **Suggested fix**: Track partial start state (set `_started = True` before awaiting phases, or use try/except in `start()` to roll back by stopping poller/audit/closing devices when anything after connect fails/cancels). Make `stop()` clean up based on actual component state rather than only `_started`.
- **Tests**: Add a test cancelling `runtime.start()` during a slowed `_prewarm` and asserting transports are closed and the audit writer/poller tasks are not left running.
