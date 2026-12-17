# Part 3 — Devices / transports / state review (2026-12-16)

Scope reviewed line-by-line: `src/switchboard/devices/*.py` (`device.py`, `profile.py`,
`registry.py`, `resolver.py`), `src/switchboard/transport/*.py` (`base.py`, `mock.py`,
`modbus_tcp.py`, `modbus_rtu.py`, `_modbus.py`), `src/switchboard/state/*.py`
(`poller.py`, `shadow.py`, `stream.py`), `config/devices/*.yaml`, and the associated tests
(`test_modbus_transport.py`, `test_p1_simulation.py`, `test_p1_rtu_simulation.py`,
`test_state.py`, `test_state_stream.py`, `test_profile.py`, `test_resolver.py`,
`test_word_order.py`), plus the callers in `gateway.py`, `config.py`, `server.py` needed to
verify contracts.

All 8 device YAML profiles were loaded with `load_devices()` and built with
`DeviceRegistry.build()` against `MockTransportFactory`; `config/signals.yaml` and
`config/policy.yaml` also load successfully against them. Address overlaps (validated by
`DeviceProfile`), group-prefix coverage, `initial` keys/encodings, and word-order plumbing
(`Device.read_point`, `Device._write_point`, `registry._apply_initial`) were checked and
found consistent. No defects found in the YAML profiles themselves.

Verified behaviours that hold as documented: big/little word-order encode/decode for
int32/uint32/float32 (and no effect on 16-bit/bits), NaN/Inf rejection in `PointSpec.encode`
and `out_of_range`, `WordOrder`/exclusive-write defaults, `Device` timestamp/quality fields,
`ShadowState` LRU + monotonic staleness + listener isolation, `ShadowBroadcaster` bounded
queue drop-oldest, and RTU shared-client/frame-id routing on the happy path.

---

### [HIGH] Real pymodbus write timeouts map to `TransportUnavailable`, so gateway reports `FAILED` instead of `UNVERIFIED` and bypasses `min_interval`
- **File**: src/switchboard/transport/_modbus.py:68-77 (specifically 73-74; contract doc at 7-11; consumer at src/switchboard/gateway.py:815-838)
- **Category**: safety
- **Confidence**: high
- **Evidence**: `normalize_error()` maps `ModbusIOException` to `TransportUnavailable`:
  ```python
  if isinstance(exc, (ConnectionException, ModbusIOException)):
      return TransportUnavailable(str(exc))
  ```
  but on timeout the gateway only treats `TransportTimeout` as "the frame may have been applied":
  ```python
  except TransportTimeout as exc:
      self._last_writes[(command.device_id, command.point)] = time.monotonic()
      receipt = CommandReceipt(... status=ReceiptStatus.UNVERIFIED, detail="写入超时，设备可能未收到也可能已执行；不自动重放...")
  except (TransportError, ProfileError, ValueError, OverflowError) as exc:
      return self._failed(command, device, f"写入失败: {exc}", decision, emergency=emergency)
  ```
  In the installed pymodbus 3.16.3 (and in pymodbus 3.x generally), a transaction timeout is
  **not** raised as `TimeoutError` — `TransactionManager.execute()` catches
  `asyncio.TimeoutError` internally and raises `_no_response(request)`, which returns a
  `ModbusIOException`. Verified directly against a local TCP server that accepts the request
  and never replies:
  ```
  write_coil(...)  ->  pymodbus.exceptions.ModbusIOException
                       'Modbus Error: [Input/Output] No response received after 0 retries...'
  ```
  Driving `ModbusTcpTransport.write(...)` against that server raises
  `TransportUnavailable`, not `TransportTimeout` (verified). Reads hit the same misclassification.
  Existing tests only inject `TimeoutError()` into `FakeClient` (test_modbus_transport.py:330,
  406), a shape pymodbus never produces on the wire, so they pass while real hardware does
  not.
- **Failure scenario**: A write to a real TCP/RTU device reaches the slave but the response is
  lost (or the slave is slow past `timeout_s`). `_write_once()` catches the `ModbusIOException`
  → `normalize_error()` → `TransportUnavailable`; `gateway._execute()` takes the generic
  `TransportError` branch:
  1. Receipt is `FAILED` with detail "写入失败", even though the actuator may have moved —
     audit and LLM are told the command failed.
  2. `_last_writes[(device, point)]` is **not** updated (only the `TransportTimeout` branch
     does that), so the `min_interval` policy rule sees no recent write and allows an
     immediate retry; the model/operator, seeing `FAILED`, is likely to retry, so a
     non-idempotent actuation (pulse/toggle/analog step) can be applied twice.
  This is exactly the case the `UNVERIFIED` status and the comment "写命令绝不重放" were
  added for.
- **Suggested fix**: Distinguish "sent, outcome unknown" from "link down before send".
  Minimal change in `normalize_error()`: map `ModbusIOException` (at least those whose message
  starts with "No response received") to `TransportTimeout`, keeping `ConnectionException` /
  `OSError` as `TransportUnavailable`. Alternatively classify exceptions raised from inside
  the `client.write_*` call in `_write_once` as an "uncertain" subtype (`TransportTimeout`)
  while connection failures from `_connect_locked()` stay `TransportUnavailable`. Optionally
  also have gateway update `_last_writes` on any write-stage error that may have hit the bus.
- **Tests**: Existing tests use `TimeoutError`; add a fake client that raises
  `pymodbus.exceptions.ModbusIOException("No response received ...")` on `write_coil` and
  assert `TransportTimeout`, and an integration test with a local server that accepts and
  never replies (as in test_p1_simulation) asserting `gateway.write()` returns
  `ReceiptStatus.UNVERIFIED` and that an immediate same-point retry is rejected by
  `min_interval`.

---

### [MEDIUM] Poller backoff is computed from a stale tick-start clock and still attempts every point of an offline device each tick
- **File**: src/switchboard/state/poller.py:140, 148-190, 194-212
- **Category**: reliability
- **Confidence**: high
- **Evidence**: `_tick()` captures `now = float(self._clock())` once at line 140, before any
  bus I/O, then uses that same stale `now` to set deadlines after the whole loop:
  ```python
  now = float(self._clock())
  ...
  for device_id, point in self._points:
      if self._next_attempt.get(device_id, 0.0) > now: continue
      ...
      reading = await self._gateway.read(device_id, point)
      ...
  # after all points, still using tick-start `now`
  self._next_attempt[device_id] = now + self._backoff(streak)
  ```
  There is also no per-device short-circuit inside the loop: once a device returns a
  link-level error (`TransportUnavailable`/`TransportTimeout`, lines 167-172 / 180-189), the
  remaining points of that same device are still read in this tick, each paying
  `timeout_s * (retries + 1)` (plus reconnect). `_backoff(streak)` at the threshold is only
  `2 * interval_s` (line 133), far shorter than the tick duration when reads time out.
  Reproduced with a 5-point failing device whose read advances the clock by 2s:
  ```
  tick 1: calls=5  clock=10  next_attempt={}
  tick 2: calls=10 clock=20  next_attempt={}
  tick 3: calls=15 clock=30  next_attempt={'dead': 22.0}
  after tick 3: clock=30, deadline 22 (already in the past)
  ```
  So the very next tick retries all points again; backoff never takes effect. The same
  stale-`now` problem applies to `_point_next` (line 209) when any earlier read was slow.
- **Failure scenario**: A device with 20-33 points (e.g. `chiller_plant` has 33) is
  unreachable over TCP with `timeout_s=1.0, retries=1`. One poller tick spends ~66s serially
  timing out every point; the backoff deadline is set relative to tick start and is already
  expired when the tick ends, so the next tick immediately repeats the ~66s attempt. Healthy
  devices' points are delayed behind it, their shadow readings go stale, and the bus is kept
  busy with the dead device despite the docstring "掉线的设备不应该拖慢每个 tick".
- **Suggested fix**: (a) track devices that already produced a device-level error in the
  current tick and `continue` over their remaining points; (b) compute backoff deadlines from
  `self._clock()` at the moment the failure is recorded (or after the loop), not from the
  tick-start snapshot; (c) keep point-level (`ProtocolError`/decode/config) failures isolated
  to the point as today.
- **Tests**: Existing `test_p2_fixes.py::test_poller_backs_off_failing_device` uses one point
  per device and instant fake reads. Add a fake gateway with N points on a failing device and
  a clock that advances during `read()`; assert one call per tick after the first link failure
  and that the next tick is skipped (`_next_attempt > now` at the real clock after the tick).

---

### [MEDIUM] Transport read retries sleep while holding the transport lock, delaying writes and emergency stop by multiple timeouts/backoffs (and blocking the whole RTU bus)
- **File**: src/switchboard/transport/_modbus.py:262-288; src/switchboard/transport/modbus_rtu.py:146 (`self._lock = self._bus.lock`)
- **Category**: safety
- **Confidence**: high
- **Evidence**: `read()` holds `self._lock` around the entire retry loop, including
  `asyncio.sleep()` backoffs and reconnection:
  ```python
  async def read(self, kind, address, count):
      _check_read_request(kind, count)
      async with self._lock:
          return await self._read_with_retry(kind, address, count)
  ```
  and inside `_read_with_retry` (still under the lock):
  ```python
  except (TransportTimeout, TransportUnavailable) as exc:
      ...
      await self._reset_connection()
      if attempt + 1 < attempts:
          await asyncio.sleep(min(_BACKOFF_BASE_S * 2**attempt, _BACKOFF_MAX_S))
  ```
  RTU transports assign `self._lock = self._bus.lock`, the lock shared by every slave on the
  same serial port. `write()` needs the same lock (`_modbus.py:309-314`), and
  `gateway.emergency_stop()` → `_execute()` → `device._write_point()` → `transport.write()`
  therefore waits for the whole in-flight read attempt chain. `StatePoller.pause()` only stops
  the *next* point (`poller.py:90-95`, checked at loop boundaries), not the in-flight
  `gateway.read()`/transport retries; the module docstring claims emergency stop waits "最多
  等一个在途读", which is actually up to `retries + 1` bus transactions plus sleeps.
- **Failure scenario**: Poller is reading a mis-addressed/offline slave when the operator hits
  emergency stop. With `timeout_s=1.0`, `retries=3`, an in-flight read holds the transport
  lock for up to `4 × 1.0s + (0.05+0.1+0.2)s ≈ 4.35s` before the first emergency-stop write
  can even start; on an RS-485 line shared by several devices, every other device's
  write/read is blocked too. A normal foreground write stuck behind such a read similarly
  waits seconds and can miss its intended timing.
- **Suggested fix**: Do not sleep (and ideally do not hold the lock across attempts): acquire
  the lock for one `_read_once` attempt, release it, perform `_reset_connection()` under the
  lock, then `await asyncio.sleep(...)` outside the lock before the next attempt. On the RTU
  path this lets other slaves and emergency writes interleave between retry attempts while
  preserving per-frame atomicity. Additionally, consider letting `StatePoller.pause()` cancel
  or mark the current tick so retries stop after the in-flight frame.
- **Tests**: Add a fake client whose `read` raises `TimeoutError` after a short delay and a
  concurrent `transport.write()` (or `gateway.emergency_stop()`) on the same transport/pool;
  assert the write starts without waiting for the retry backoff sleeps and completes within
  roughly one attempt's timeout.

---

### [MEDIUM] Poller exponential backoff overflows after ~1000 consecutive failures (~17h), aborting tick bookkeeping and spamming exceptions
- **File**: src/switchboard/state/poller.py:132-134 (used at 199 and 209)
- **Category**: reliability
- **Confidence**: high
- **Evidence**:
  ```python
  def _backoff(self, streak: int) -> float:
      factor = float(2 ** (streak - self._max_errors + 1))
      return min(self._interval * factor, _BACKOFF_MAX_S)
  ```
  `_failures`/`_point_failures` streaks have no cap: a permanently offline device or
  permanently bad point is retried every 60s after the cap, incrementing `streak` each time.
  Once `streak - _max_errors + 1` reaches 1024, `2 ** exponent` is a huge int; `float(...)`
  raises `OverflowError: int too large to convert to float` (verified: `float(2**1024)`
  raises). With the default `max_consecutive_errors=3`, `interval_s=1.0`, the 60s cap is
  reached around streak 8, and streak 1026 is reached after roughly 1017 × 60s + ~2 min
  ≈ 17 hours of continuous failure. Even before 1024 the `float()` of a huge int could raise
  for `streak - max + 1 == 1024`.
  The exception is raised inside `_tick()` at line 199/209 after reads, so `_run()` logs
  "状态刷新周期异常" every tick and the rest of `_tick()` (remaining device/point backoff
  updates and `_consecutive_error_ticks`) is skipped; since `_next_attempt` was not updated,
  the device/point is retried on every subsequent tick instead of every 60s.
- **Failure scenario**: A controller is offline for >17h (common in a 24/7 hospital
  deployment). Every 1s tick attempts all its points, then `_backoff(1026)` raises
  `OverflowError`; the poller logs a traceback each tick, stops applying backoff entirely,
  and permanently misreports consecutive errors. Same for a single point with a persistently
  bad register address left in the poll list.
- **Suggested fix**: Cap the exponent before exponentiation (e.g.
  `exponent = min(streak - self._max_errors + 1, 16)`), or short-circuit when
  `streak - self._max_errors + 1 >= 32` and return `_BACKOFF_MAX_S`, or cap the streak counters
  when updating them. This keeps the 60s ceiling without big-int growth.
- **Tests**: Add a direct test `poller._backoff(5000) == 60.0` (and `_backoff(1026)` does not
  raise), plus a tick loop with a fake clock for a failing device for enough iterations to
  cross the threshold, asserting no exception and that the device is skipped for 60s.

---

### [LOW] `parse_duration` raises `KeyError` for uppercase units and `OverflowError` for huge integer inputs instead of `ValueError`
- **File**: src/switchboard/devices/profile.py:26-27, 39-46, 47-51
- **Category**: correctness
- **Confidence**: high
- **Evidence**: The regex is compiled with `re.IGNORECASE` and captures the original unit
  text, but line 51 looks it up with the exact-case key:
  ```python
  match = _DURATION_RE.match(str(value))
  ...
  number, unit = match.groups()
  seconds = float(number) * _UNIT_SECONDS[unit or "s"]
  ```
  `_UNIT_SECONDS` only has lowercase keys (`"ms","s","m","h"`). Verified:
  `parse_duration("500MS")` → `KeyError: 'MS'`; `parse_duration("5S")` → `KeyError: 'S'`.
  Also in the numeric branch `float(value)` on a huge int (e.g. YAML `stale_after: 1000...`
  with 400 digits) raises `OverflowError` before the `math.isfinite` check.
  `PointSpec` field validation only converts `ValueError`/`AssertionError` to pydantic
  errors; when `load_device_profile` catches broad `Exception` the config error message
  becomes a raw `KeyError('MS')` rather than the promised "无法解析时长" message, and direct
  `parse_duration()` callers get the wrong exception type.
- **Failure scenario**: A profile writes `min_interval: 500MS` (or a duration field copied
  from a vendor datasheet in uppercase); loading fails with an unhelpful `KeyError: 'MS'`
  instead of accepting the unit (the `IGNORECASE` flag indicates uppercase was meant to be
  accepted), or could escape callers that only catch `ValueError`/`ProfileError`.
- **Suggested fix**: Normalise the unit before lookup:
  `seconds = float(number) * _UNIT_SECONDS[(unit or "s").lower()]`. In the numeric branch,
  wrap `float(value)` in `try/except OverflowError` and raise the normal `ValueError` message.
- **Tests**: Add `parse_duration("500MS") == timedelta(milliseconds=500)`,
  `parse_duration("2M") == timedelta(minutes=2)`, and a huge-int case asserting `ValueError`
  (not `OverflowError`).

---

### [LOW] Implicit emergency safe value (0 with no `min_value`) is not validated for dtype representability at load time
- **File**: src/switchboard/devices/profile.py:195-203, 224-234 (bounds check at 148-157)
- **Category**: safety
- **Confidence**: high
- **Evidence**: `_check_consistency()` explicitly validates an explicit `emergency_value`
  against the dtype (lines 195-203: "急停值必须能编码进目标寄存器：否则真正急停时该点才会
  在 encode 阶段失败"), and validates configured `min_value`/`max_value` via the bounds loop.
  But the fallback `emergency_safe_value` for a register point with no `emergency_value` and
  no `min_value` is the literal `0` (line 234), which is never passed through
  `_check_raw_representable`. Verified with:
  ```python
  PointSpec(name="x", kind=PointKind.HOLDING_REGISTER, address=0,
            dtype=DataType.UINT16, offset=100000.0, scale=1.0)
  # loads OK; emergency_safe_value == 0
  # spec.encode(0) -> ProfileError: 映射到 -100000，超出 uint16 可表示范围 0..65535
  ```
  `DeviceCommand` construction in `gateway.emergency_stop()` does not encode, so the failure
  only appears during the emergency write, where `_execute()` catches `ProfileError` and
  converts it to a `FAILED` receipt; the batch continues, so that point simply never gets
  driven to its safe state.
- **Failure scenario**: A profile uses a non-zero `offset` or large scale with a dtype whose
  raw range cannot represent `(0 - offset)/scale` (e.g. `uint16` with `offset: 100000`, or an
  extreme `offset`/tiny `scale` producing a non-finite raw). The profile loads cleanly, but
  when `emergency_stop()` runs, `encode(0)` raises `ProfileError`, the point is reported
  `FAILED` and left in its previous state during an emergency.
- **Suggested fix**: In `_check_consistency()`, when `self.emergency_stop` is true and
  `self.emergency_value is None` and not `self.kind.is_bit`, and `self.min_value is None`,
  validate the implicit fallback:
  ```python
  self._check_raw_representable(
      (0.0 - self.offset) / self.scale, what="隐式急停安全值 0"
  )
  ```
  (the `min_value is not None` case is already covered by the bounds loop).
- **Tests**: Add a profile/spec test with `dtype=uint16, offset=100000` (and default
  `emergency_stop`), asserting `ValueError`/load failure mentioning the emergency safe value;
  also verify a bit point and a normal `scale=0.1` setpoint still load.

---

### [LOW] `TransportConfig.timeout_s` accepts `inf`, which makes waits never time out and can hold the transport lock forever
- **File**: src/switchboard/transport/base.py:47
- **Category**: reliability
- **Confidence**: high
- **Evidence**: `timeout_s: float = Field(default=1.0, gt=0)` rejects `nan` but accepts
  `float("inf")` (verified: `TransportConfig(kind="mock", timeout_s=float("inf")).timeout_s
  == inf`). YAML `timeout_s: .inf` parses to `inf`. This value is passed straight to
  `AsyncModbusTcpClient(timeout=...)` / `AsyncModbusSerialClient(timeout=...)`. In Python
  3.11+, `asyncio.wait_for(future, timeout=math.inf)` does not raise and does not time out
  (verified: a pending future is still pending after 0.1s and only ends when cancelled), so a
  non-responding slave would stall the read/write indefinitely while holding the shared
  transport lock (see the lock finding above). Other numeric config fields in
  `devices/profile.py` explicitly enforce finite values; this one does not.
- **Failure scenario**: An operator edits a device profile's `transport.timeout_s` to `.inf`
  (or a generated config contains it); validation passes, then the first unresponsive device
  hangs the poller tick and any write/emergency stop waiting on that transport lock forever.
- **Suggested fix**: Add a finite validator on `timeout_s` (e.g.
  `@field_validator("timeout_s")` raising `ValueError` when `not math.isfinite(v)`), and
  optionally an upper bound (e.g. `le=60`).
- **Tests**: Add a `TransportConfig` validation test rejecting `timeout_s=float("inf")` (and
  NaN) with a `ValidationError`/`ValueError`.

---

### [LOW] `DeviceRegistry.connect_all()` does not catch `ProfileError` from RTU reconnect (`_attach`), so one device can abort the whole connect batch
- **File**: src/switchboard/devices/registry.py:85-99; src/switchboard/transport/modbus_rtu.py:73-82, 144, 155-157
- **Category**: api-contract
- **Confidence**: medium
- **Evidence**: `connect_all()` documents "单台失败不阻断其他设备" and only catches
  `TransportError`:
  ```python
  async def _connect(device: Device) -> tuple[str, str | None]:
      try:
          await device.connect()
          return device.id, None
      except TransportError as exc:
          return device.id, str(exc)
  ```
  But `ModbusRtuTransport.connect()` calls `_attach()` → `SerialBusPool.acquire()`, which
  raises **`ProfileError`** (not a `TransportError`) when the port is currently owned by a bus
  with different framing:
  ```python
  if owner is not None and owner != key:
      raise ProfileError(f"串口 {port} 已按 {owner} 打开，与当前配置 {key} 不一致; ...")
  ```
  `_attach()` is reached whenever the transport was previously `close()`d and later reconnects
  (`self._bus is None`). `asyncio.gather` then propagates the `ProfileError`, aborting all
  connections and `Runtime.start()` instead of returning a per-device error; `connect_all`'s
  result contract is violated. (`ModbusRtuTransport.read()`/`write()` can raise the same
  `ProfileError` from `_attach()`; those are caught by `gateway.read/write`, so the gap is
  specific to `connect_all`.)
- **Failure scenario**: In one process (e.g. a library caller or a test/restart path sharing
  the default pool), transport A on `COM3` is closed/released, a new runtime/device B on
  `COM3` with different baudrate is constructed and connected, then A's runtime calls
  `start()`/reconnects: `A.connect()` raises `ProfileError` from `_attach`; `connect_all`
  aborts and no other device is reported/connected.
- **Suggested fix**: Catch `(TransportError, ProfileError)` in `_connect()` and return the
  message as that device's error (other devices still connect), or have
  `ModbusRtuTransport.connect()` normalize the pool conflict to `TransportUnavailable`/
  `ProfileError` consistently and document the contract.
- **Tests**: Add a test using a shared `SerialBusPool`: create/close transport A (9600),
  create/connect transport B (19200) on the same port, then call
  `DeviceRegistry.connect_all()` (or `A.connect()`) and assert one device gets an error while
  B still connects / no exception escapes.
