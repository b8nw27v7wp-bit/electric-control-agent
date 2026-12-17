# Part 2 — Policy engine / audit / policy+scene config review (2026-12-16)

Scope reviewed line-by-line: `src/switchboard/policy/engine.py`, `src/switchboard/policy/audit.py`,
`config/policy.yaml`, `config/scenes.yaml`, `tests/test_policy_rules.py`,
`tests/test_policy_reload.py`, `tests/test_policy_watch_points.py`, `tests/test_audit.py`,
`tests/test_audit_events.py`, `tests/test_audit_cli.py`, plus callers in `gateway.py`,
`config.py`, `models.py`, `server.py`, `cli.py`, `devices/profile.py`.

Config files `config/policy.yaml` and `config/scenes.yaml` were checked against all device
profiles: every writable bit point on the seven confirm-covered devices is listed in a
`require_confirm` rule, every writable analog point (fresh_air_plant + hx valves) is covered by
a range rule, scene signals/steps are valid and within range, and scene step counts are below
`max_points_per_command` (12). No defects found in the YAML files themselves.

---

### [HIGH] Overlapping confirmation requirements make an operation permanently unconfirmable
- **File**: src/switchboard/policy/engine.py:588-613 (interaction with src/switchboard/gateway.py:568-596)
- **Category**: correctness
- **Confidence**: high
- **Evidence**: `_evaluate()` returns on the **first** confirm rule that matches: the global
  `confirm_threshold` check (lines 590-600) runs before the `RequireConfirmRule` loop (lines
  601-613), each calling `make_token(command, <single rule id>, ...)`. `gateway.confirm()` then
  re-evaluates with `ignore_confirm_rule=info.rule_id` (gateway.py:568-570) and rejects whenever
  the recheck verdict is not `ALLOW` (gateway.py:575-596):
  ```python
  recheck = self._policy.evaluate(command, ctx, ignore_confirm_rule=info.rule_id)
  if recheck.verdict is not PolicyVerdict.ALLOW:
      if recheck.verdict is PolicyVerdict.CONFIRM:
          detail = "确认后复核又命中新的确认规则（...）；请重新发起操作"
  ```
  When a command matches two confirm rules, the token is signed for only one id; skipping that id
  on recheck leaves the other rule, which returns `CONFIRM` and rejects. Re-issuing the write
  produces a token for the first rule again, so every retry fails the same way.
- **Failure scenario**: With the shipped `config/policy.yaml` (`confirm_threshold: high`, scoped
  `CF-*` rules with `risk_at_least: low`), any HIGH-risk write to a covered point, e.g.
  `switchboard set heating_plant boiler_1_enable off --risk high`:
  1. `write()` → `CONFIRM_PENDING`, `rule_id="risk_threshold"` (global threshold matched first).
  2. `confirm(token)` → `REJECTED`, `rule_id="CF-heating"`, detail says re-initiate.
  3. Re-issuing returns another `risk_threshold` token; confirming is rejected again — an infinite
     loop. Same with two overlapping scoped `require_confirm` rules, or after a hot reload adds a
     second matching confirm rule (the CLAUDE.md C4 case): the old token is rejected and the
     re-issued token is also rejected forever.
  Reproduced locally against `make_rig()` with `confirm_threshold: high` + scoped `CF-r1`
  (`risk_at_least: low`): both confirm attempts returned `REJECTED` with `rule_id="CF-r1"`.
- **Suggested fix**: Make the token bind **all** confirm rule ids that matched at issuance.
  Collect the matched confirm rules in `_evaluate` (global `risk_threshold` plus every matching
  `RequireConfirmRule`) and encode/sign that id set in the token payload; add
  `ignore_confirm_rules: Collection[str]` to `_evaluate`/`evaluate`; on `confirm()` skip every id
  in the signed set while still returning `CONFIRM` for any matched rule id not in that set (so
  rules added by hot reload still reject old tokens). Alternatively, have `_evaluate` aggregate
  all confirm matches and return a single token binding the set.
- **Tests**: Existing `tests/test_review_high_core.py::test_confirm_recheck_uses_original_high_risk_for_new_rule`
  only asserts the old token is rejected; it never checks that a fresh token can succeed. Add:
  (a) `confirm_threshold: high` + scoped `risk_at_least: low`, `risk=HIGH` → confirm returns
  `APPLIED`; (b) two overlapping scoped rules → confirm succeeds; (c) hot reload adds a second
  matching rule → old token rejected, newly issued token confirms `APPLIED`.

---

### [MEDIUM] Audit JSONL lines containing U+2028/U+2029/NEL are split and lost on read
- **File**: src/switchboard/policy/audit.py:136-150 (writer side: src/switchboard/policy/audit.py:105-114)
- **Category**: reliability
- **Confidence**: high
- **Evidence**: `AuditRecord.to_jsonl()` uses `json.dumps(..., ensure_ascii=False)`, which leaves
  Unicode line-separator characters (U+2028, U+2029) and NEL (U+0085) unescaped inside JSON string
  fields. `read_jsonl()` splits with `text.splitlines()`:
  ```python
  text = data.decode("utf-8-sig", errors="replace")
  for lineno, line in enumerate(text.splitlines(), start=1):
  ```
  `str.splitlines()` treats U+2028/U+2029/U+0085 as line boundaries. Verified in the project venv:
  an `AuditRecord` with `reason="hello\u2028world"` serialises to one valid JSON object, but
  `line.splitlines()` returns 2 fragments; `read_jsonl()` reports both as bad lines and discards
  the record.
- **Failure scenario**: An LLM answer, chat request, or copied web/Word text puts U+2028/U+2029
  into `command.reason`, `detail`, `event_data`, or `event`; the sink writes one physically valid
  JSONL line, but `switchboard audit`, `read_audit_log()`, or export re-read sees two malformed
  lines and loses the record (and prints bogus warnings). This defeats the "事故现场能读出现有
  记录" contract for exactly the records that describe a command.
- **Suggested fix**: Split only on the writer's line terminator (`text.split("\n")`, stripping a
  trailing `\r` per line), or iterate `io.StringIO(text, newline="\n")`. Optionally also escape
  U+2028/U+2029/U+0085 in `to_jsonl()` (e.g. replace with `\u2028` escapes) so other line-oriented
  tools cannot break the file format.
- **Tests**: Add a round-trip test: write an `AuditRecord` whose `reason`/`event_data` contain
  `\u2028`, `\u2029`, `\u0085` through `to_jsonl()` + newline, then assert `read_jsonl()` returns
  one record with `problems == []` and the original string; also assert CLI `audit --file` shows
  the record.

---

### [MEDIUM] Oversized integer command value raises OverflowError in policy evaluation instead of a deny
- **File**: src/switchboard/policy/engine.py:502-510 (also src/switchboard/policy/engine.py:205-211)
- **Category**: correctness
- **Confidence**: high
- **Evidence**: `DeviceCommand._finite_value` (models.py:193-203) only rejects non-finite
  **floats**; `PointValue = bool | int | float` keeps arbitrary-precision Python ints. In
  `_evaluate`:
  ```python
  if not isinstance(command.value, bool):
      if not math.isfinite(float(command.value)):
          return PolicyDecision.deny("static", ...)
      try:
          spec.check_range(float(command.value))
      except ProfileError as exc:
          return PolicyDecision.deny("range", str(exc))
      ...
      numeric = float(command.value)
  ```
  `float(10**400)` raises `OverflowError`, which is not caught anywhere in the policy path.
  Verified in the venv: `DeviceCommand(..., value=10**400)` validates, and `float(value)` raises
  `OverflowError: int too large to convert to float`. The same uncaught conversion exists in
  `InterlockCondition.matches()` lines 206-212, whose `except (TypeError, ValueError)` does not
  catch `OverflowError`, so a huge-int reading in the snapshot raises instead of returning the
  fail-closed `True`.
- **Failure scenario**: `switchboard set fresh_air_plant ahu_1_temp_setpoint <401+ digit integer>`
  (CLI `_parse_value` in cli.py parses any digit string via `int`) or any direct/API caller
  constructing a `DeviceCommand` with a huge int: `PolicyEngine.evaluate` raises `OverflowError`
  out of `gateway.write()` before any `CommandReceipt` or audit record is produced — a crash/500
  instead of a `REJECTED` receipt with rule_id `static`/`range`.
- **Suggested fix**: Convert once inside a guard, e.g.
  ```python
  try:
      numeric = float(command.value)
  except (OverflowError, TypeError, ValueError):
      return PolicyDecision.deny("static", f"{command.point} 的值超出可表示范围，收到 {command.value!r}")
  if not math.isfinite(numeric): ...
  spec.check_range(numeric); ...
  ```
  and add `OverflowError` to the conversion try/except in `InterlockCondition.matches` (treat as
  `True`, fail-closed). Consider also bounding ints in `DeviceCommand._finite_value`.
- **Tests**: Add evaluation tests with `value=10**400` and `-10**400` on a register point
  asserting `verdict == DENY` (`rule_id` `static`) and no bus traffic; add an interlock-match test
  with a huge-int reading asserting `matches()` returns `True`; add CLI `set` test asserting exit
  code 2/rejection rather than traceback.

---

### [LOW] JsonlSink retention keeps keep+1 shards once shard mode is used (Windows rename-failure path)
- **File**: src/switchboard/policy/audit.py:553-564 (with src/switchboard/policy/audit.py:521-551)
- **Category**: reliability
- **Confidence**: high
- **Evidence**:
  ```python
  files = sorted(self.path.parent.glob(pattern), key=_mtime)
  files = [item for item in files if item != self._active]
  excess = max(len(files) - self._keep, 0)
  removable = [item for item in files if item != protect]
  for old in removable[:excess]:
      with suppress(OSError):
          os.remove(old)
  ```
  In the rename-failure path (`_rotate` lines 539-543) `_open(rotated)` sets `_active = rotated`,
  then `_prune(protect=rotated)` filters that active/protect shard out of `files`, so
  `excess = len(other_shards) - keep`, leaving `keep` other shards **plus** the active shard
  (`keep + 1`). In persistent shard mode (`_rotate` lines 549-551), `_prune` is called before
  `_open(self._new_shard())`, so the soon-to-be-active shard is not counted either; at steady
  state each rotation has `keep` old shards + the new active shard = `keep + 1` files matching
  `audit-*.jsonl`. The existing test `tests/test_audit.py::test_prune_keeps_at_most_n_files`
  only exercises the normal POSIX rename path where the active file is `audit.jsonl` (not matched
  by the shard glob) and therefore passes. Additionally `_prune` sorts by `_mtime`, which the
  `audit_files()` docstring (lines 174-179) explicitly says can tie on Windows' ~16ms timestamp
  resolution; tied mtimes can make `sorted` delete a newer shard instead of the oldest.
- **Failure scenario**: On Windows, a running `serve` process holds `audit.jsonl` open; a CLI
  `set` or another process rotates and fails `rename`, entering shard mode. With `keep: 10`,
  disk ends up retaining 11 shards indefinitely; with coarse mtime ties and rapid rotations, a
  newer shard can be pruned while an older one survives.
- **Suggested fix**: Count the active/protect shard in the retention budget (e.g. compute
  `excess` on all shards including `protect`/active, or perform pruning after deciding/opening
  the next active file and count all matching files minus `keep`), and sort shards by filename
  timestamp+sequence (like `audit_files`) with mtime only as tie-breaker.
- **Tests**: Simulate rename failure (monkeypatch `Path.rename` to raise `OSError`) and rotate
  many times with `keep=2`; assert `len(glob("audit-*.jsonl")) <= keep` and the newest shards are
  retained. Add a prune test with tied mtimes asserting the lexicographically oldest shard is
  removed.

---

### [LOW] Records written after or during JsonlSink.stop() report audit_ok=True but may never be persisted
- **File**: src/switchboard/policy/audit.py:394-408 (with src/switchboard/policy/audit.py:336-361)
- **Category**: concurrency
- **Confidence**: medium
- **Evidence**: `_drain()` sets `self._task = None` before waiting for the writer/flush
  (line 342). `write()` only marks degraded when `self._task is not None and self._task.done()`
  (lines 400-402). After `stop()` completes, `_task` is `None`, so `write()` enqueues into the
  queue and returns `not self._degraded` = `True`, even though no writer task exists and
  `_flush_pending()` has already run; the record stays queued (and is lost at process exit)
  while the receipt records `audit_ok=True`. Similarly, a `write()` that lands after
  `_flush_pending()` drained the queue during `stop()` (between line 361 and the caller
  returning) is left stranded even though the sink was healthy.
- **Failure scenario**: A request or scheduled task calls `gateway.write()` concurrently with
  `Runtime.stop()` (which awaits `audit.stop()` and yields in `_drain`); the audit record is
  reported as accepted (`audit_ok=True`) but never reaches disk, silently breaking the
  "每条命令都留一条记录" audit contract during shutdown.
- **Suggested fix**: Add an explicit `_stopped`/`_accepting` flag. Set it in `_drain` before
  signalling, have `write()` return `False` (and mark degraded) when not accepting, and in
  `stop()` either drain the queue once more after setting the flag or reject new writes. Reset
  the flag in `start()`.
- **Tests**: Call `sink.write()` after `await sink.stop()` and assert it returns `False`/
  degraded (or is flushed); add a test that issues `write()` while `stop()` is awaiting and
  asserts the record either appears on disk or is explicitly reported as not accepted.

---

### [LOW] Sub-second confirm_ttl_s is rounded up to the next wall-clock second
- **File**: src/switchboard/policy/engine.py:647-651 (verification: src/switchboard/policy/engine.py:698)
- **Category**: security
- **Confidence**: high
- **Evidence**:
  ```python
  created = utcnow().timestamp()
  issued_us = int(created * 1_000_000)
  expires = int(created + self._config.confirm_ttl_s)
  if expires <= int(created):
      expires = int(created) + 1
  ```
  and verification uses `if not rule_id or int(utcnow().timestamp()) >= expires: return None`.
  `PolicyConfig.confirm_ttl_s` allows any positive float (`gt=0`). If `ttl=0.05` and
  `created=100.01`, `int(100.06)=100 <= int(100.01)=100`, so `expires` is forced to `101`; the
  token stays valid until wall-clock second 101, i.e. ~0.99s instead of 0.05s (up to ~20x the
  configured TTL). Even for larger TTLs of 120s the integer floor makes expiry up to 1s early
  (conservative), but the sub-second branch is the opposite direction.
- **Failure scenario**: Operator configures a very short confirmation window (e.g.
  `confirm_ttl_s: 0.5` for a bench/test or high-risk site) in the sub-second or fractional range;
  an issued token remains usable until the next whole second boundary, violating the configured
  expiry.
- **Suggested fix**: Carry the expiry with sub-second precision (e.g. sign `expires_us` as an
  integer microsecond epoch, or format `f"{created + ttl:.6f}"` in the token payload and compare
  floats with the same clock), keeping `issued_us` and expiry consistent. Remove the
  `expires <= int(created)` rounding-up branch.
- **Tests**: Monkeypatch `utcnow` to a fixed fractional time; with `confirm_ttl_s=0.05`, assert
  the token verifies before `created+0.05` and is rejected at `created+0.06` (currently it would
  still verify).

---

### [LOW] Emergency fallback value (0) can violate the point's own max_value or encoding
- **File**: src/switchboard/devices/profile.py:224-234 (cross-module: src/switchboard/policy/engine.py:502-524)
- **Category**: safety
- **Confidence**: medium
- **Evidence**: `PointSpec.emergency_safe_value` returns `min_value if self.min_value is not None
  else 0` for analog points, but `_check_consistency` (profile.py:173-207) validates min/max and
  raw representability only for an explicitly configured `emergency_value`, never for this
  fallback. The policy engine keeps the range check on the emergency path
  (engine.py:502-524; `_evaluate` returns `allow` only at line 530 after step 2):
  ```python
  if ctx.emergency:
      return PolicyDecision.allow("急停路径")
  ```
  Consider a writable register point with `max_value: -5` and no `min_value` (allowed because
  `_check_consistency` only rejects `min_value >= max_value` when both are present): the
  fallback emergency value is `0`, `spec.check_range(0.0)` raises "高于上限 -5", so
  `PolicyDecision.deny("range", ...)` rejects the emergency command. Similarly, a point with
  `offset` such that engineering 0 is not raw-representable (e.g. `uint16`, `offset: 100`,
  `min_value`/`max_value` unset) fails later in encoding instead of at load.
- **Failure scenario**: A profile defines a negative-only setpoint (max < 0, min omitted) or a
  nonzero-offset unsigned register with no min_value and no explicit emergency_value; during
  `emergency_stop()` the generated safe value is 0, the policy range check rejects it (or encode
  fails), so a point with `emergency_stop: true` is not driven to a safe value — silently
  defeating the emergency coverage contract.
- **Suggested fix**: Validate the computed fallback in `PointSpec._check_consistency` using the
  same range + `_check_raw_representable` checks as explicit `emergency_value`, or derive the
  fallback from an in-range/representable bound (e.g. clamp to min/max; require an explicit or
  valid emergency value when no in-range fallback exists).
- **Tests**: Add a profile test for a point with `max_value: -5` and no `min_value` (and an
  offset variant) asserting validation rejects it or that `emergency_stop()` produces an applied
  receipt with a valid in-range value; add an emergency policy test asserting fallback value is
  accepted by `check_range`.
