# Review part 6 — agent / weather / scheduling

Scope: `src/switchboard/agent/*.py`, `src/switchboard/weather/*.py`, `src/switchboard/scheduling/*.py`,
`config/{llm,weather,runtime}.yaml`, related tests. Read-only review, verified against code and
small throwaway scripts (no source files modified). Slice tests: 80 passed.

---

### [HIGH] finish_run overwrites REVOKED/EXPIRED approval status, resurrecting a cancelled task
- **File**: src/switchboard/scheduling/store.py:983-993 (also 535-556 `cancel_task`, 479-480 `approve_task`)
- **Category**: security
- **Confidence**: high
- **Evidence**:
  ```python
  # finish_run()
  if status is RunStatus.NEEDS_REAPPROVAL:
      sets.extend([
          "approval_status = ?",
          "approval_revoked_at = ?",
          "approval_reason = ?",
      ])
      params.extend([ApprovalStatus.NEEDS_REAPPROVAL.value, _iso(moment), detail[:500]])
  ...
  conn.execute(f"UPDATE schedules SET {', '.join(sets)} WHERE id = ?", params)
  ```
  The UPDATE has no `AND approval_status = 'approved'` guard (contrast `mark_needs_reapproval`, which
  does guard it at lines 615-623). `cancel_task` writes `approval_status = revoked`; `approve_task`
  refuses only `REVOKED` (line 479). Verified with a script: claim a due task, call
  `cancel_task(...)` -> `revoked`; then `finish_run(..., status=NEEDS_REAPPROVAL)` ->
  `approval_status=needs_reapproval`; then `approve_task(...)` succeeds and returns
  `approved` + a valid `WriteGrant` (fresh `approval_expires_at`, `revoked=False`).
- **Failure scenario**: Task is due and claimed (`running_since` set, grant_id = task.id). While the
  skill is running, the operator cancels the task (`cancel_task`: `revoked`, `enabled=0`). The
  in-flight `ctx.write(..., grant_id=task.id)` asks `get_write_grant` -> `None` (status is revoked),
  so policy returns `CONFIRM_PENDING`. `SchedulerRunner._execute` maps any `CONFIRM_PENDING` to
  `RunStatus.NEEDS_REAPPROVAL` (runner.py:258-262); `finish_run` then flips the row from `revoked`
  to `needs_reapproval`. Anyone (Web `POST /api/schedules/{id}/approve`, CLI `schedule approve`, or
  another operator who sees "needs_reapproval") can now re-approve the cancelled task; `approve_task`
  re-enables it, recomputes `next_run_at`, freezes a fresh policy hash/generation and a fresh grant
  is issued. The "取消不可恢复" / "任务被取消 -> 授权失效" contract is violated, and the cancelled
  task resumes unattended writes.
- **Suggested fix**: Make the state transition conditional in SQL or check the row read in the same
  transaction, e.g. split the `NEEDS_REAPPROVAL` block into a separate
  `UPDATE schedules SET approval_status=?, approval_revoked_at=?, approval_reason=?, ... WHERE id=?
  AND approval_status='approved'` (or read the task with `_get(conn, task_id)` first and only
  transition from `APPROVED`). `finish_run` should still clear `running_since/running_owner` and
  update `last_*` for any status.
- **Tests**: Add `test_finish_run_needs_reapproval_does_not_override_revoked` in
  `tests/test_schedules.py`: claim, `cancel_task`, `finish_run(NEEDS_REAPPROVAL)`, assert status is
  still `REVOKED` and `approve_task` raises `ScheduleError("已取消")`, `get_write_grant(...) is None`.
  Same for an `EXPIRED` task.

---

### [MEDIUM] Estop grant invalidation depends on a best-effort hook updating a second counter; a missed hook leaves old approvals valid after reset
- **File**: src/switchboard/scheduling/store.py:578-606 and 669-692; src/switchboard/gateway.py:226-235, 677-690; src/switchboard/config.py:544-575
- **Category**: security
- **Confidence**: medium
- **Evidence**: The shared estop latch/generation lives in `estop_state.db` (`SqliteEstopState`, incremented
  by `gateway._latch_estop` at gateway.py:679-685). Approvals and grant checks use a *different*
  counter, `schedules.db:schedule_meta.estop_generation`, which only advances via the synchronous
  hook `_estop_hook` -> `store.register_estop` (config.py:544-552, gateway.py:686-690; hook
  exceptions are swallowed and only logged: "任务授权可能未作废"). `approve_task` freezes the
  schedule_meta value (store.py:509-519) and `get_write_grant` compares it to the same schedule_meta
  value (store.py:679-681). In `_valid_grant` the shared generation is consulted only in the
  `elif` branch, i.e. **never** in production because `_grant_generation_provider` is always
  installed when the scheduler store exists (gateway.py:226-235).
- **Failure scenario**: `switchboard stop` (CLI process) latches `estop_state.db` (shared generation
  G -> G+1, halted=1), then `register_estop` raises/is skipped (SQLite locked/disk error, or the
  process dies between the shared latch and the hook call at gateway.py:686-690). `schedules.db`
  still has `estop_generation=G` and the task remains `APPROVED` with `approval_estop_generation=G`.
  Later `switchboard resume` (CLI) or `/api/resume` clears `halted` (with `serve` not running, no
  runner tick observed the halted state). On the next run, `get_write_grant(task.id)` returns the
  grant (status APPROVED, generation G == schedule_meta G), `_valid_grant` only checks the
  schedule_meta value, and the scheduled write executes without any human re-approval — contradicting
  docs/scheduling-weather.md ("发生急停...所有已批准任务立即失效；复位后必须人工重新批准").
- **Suggested fix**: Use one persisted generation as the source of truth. E.g. have `approve_task`
  freeze the generation from `SqliteEstopState` (or store the estop generation/estop_at stamp in
  estop_state.db), and in `_valid_grant` require the grant generation to match **both** the shared
  estop generation and the scheduler-store generation (`if grant.estop_generation != self.estop_generation: return None` regardless of
  `_grant_generation_provider`). Alternatively make `register_estop` write into the same
  `estop_state.db` table/transaction as the latch so they cannot diverge.
- **Tests**: Add a test where `store.register_estop` is monkeypatched to raise, then run
  `gateway.emergency_stop()`, `gateway.reset_estop()`, and assert `store.get_write_grant(task.id) is None`
  and the runner does not claim the task.

---

### [MEDIUM] Emergency stop waits synchronously on SQLite (BUSY up to 5-10 s) before any hardware command is sent
- **File**: src/switchboard/scheduling/store.py:578-606, 272-284; src/switchboard/gateway.py:640, 677-690; src/switchboard/config.py:544-552
- **Category**: safety
- **Confidence**: high
- **Evidence**: `CommandGateway.emergency_stop()` calls `self._latch_estop(now, ...)` synchronously at
  line 640, before building commands and before `await self._write_many(commands, ..., emergency=True)`
  (line 675). `_latch_estop` calls `self._shared_estop.latch(moment)` (SQLite `BEGIN IMMEDIATE`,
  busy_timeout 5000 ms in estop_state.py:97-102) and then `self._estop_hook(actor, reason)` ->
  `ScheduleStore.register_estop`, which opens a new connection with `sqlite3.connect(..., timeout=10.0)`,
  `PRAGMA busy_timeout = 5000` and `BEGIN IMMEDIATE` (store.py:274-278, 589). All of this runs on the
  event loop inside the emergency-stop request.
- **Failure scenario**: An operator triggers emergency stop from Web/CLI while another connection holds a
  write lock on `schedules.db` (or `estop_state.db`), e.g. Windows file lock/antivirus, a slow disk,
  or a concurrent `approve`/`claim_due_tasks` transaction. `register_estop` waits up to 5 s (10 s at
  connect); `SqliteEstopState.latch` can wait another 5 s. No emergency write command is even
  constructed/dispatched until both timeouts expire; the whole event loop (SSE, other requests) is
  blocked as well. This conflicts with the stated design "急停路径不引入异步等待"/fast deterministic
  estop and with the audit retirement "急停最多等当前一次写操作".
- **Suggested fix**: Send the emergency hardware writes first (or launch them concurrently), and run
  the grant-invalidation hook in a worker thread/after dispatch with a short timeout instead of on
  the critical path (the latch itself can stay synchronous, but keep its busy timeout very small).
  At minimum, call the hook via `asyncio.to_thread` inside `emergency_stop` after `await`ing or
  concurrently with the emergency batch, and bound the hook's connect/busy timeout.
- **Tests**: Patch `store.register_estop` with a function that blocks for e.g. 0.5 s (or waits on an
  event) and assert `emergency_stop()`'s hardware writes are issued without waiting for the hook
  (e.g. timeout/ordering assertion), mirroring `test_tick_runs_sync_store_io_in_thread_and_does_not_block_loop`.

---

### [MEDIUM] stop_reason == "max_tokens" is ignored: truncated model output is returned as a complete answer (and truncated tool calls are dispatched)
- **File**: src/switchboard/agent/loop.py:174-200 (line 184-185), src/switchboard/agent/llm.py:204-209, src/switchboard/agent/openai_compat.py:278-286
- **Category**: correctness
- **Confidence**: high
- **Evidence**: `LLMTurn.stop_reason` is populated by both adapters (`"max_tokens"` for Anthropic
  `stop_reason == "max_tokens"`, openai_compat maps `finish_reason == "length"` to `"max_tokens"`),
  but grep shows no consumer besides construction. In `_run_steps`:
  ```python
  messages.append(_assistant_message(turn))
  if not turn.tool_calls:
      return turn.text or "（模型没有给出答复）"
  ```
  Neither the max-step loop nor `run_turn`/`AgentSession.send` inspects `turn.stop_reason`.
- **Failure scenario**: A configured provider (llm.yaml: deepseek/qwen `max_tokens: 4000`, anthropic
  `max_tokens: 8000` with adaptive thinking that may consume the budget before text) returns
  `finish_reason: "length"` / `stop_reason: "max_tokens"` with partial text and no tool_calls. The
  loop returns that truncated sentence (or "（模型没有给出答复）" when only thinking was emitted) as
  the final answer; the user/model history records it as a normal assistant reply, with no
  indication that the output is incomplete. For an operations assistant reporting device actions this
  can silently drop the second half of instructions/results. If `stop_reason == "max_tokens"` and the
  response still contains a (possibly clipped) tool_use block, `_run_steps` will also dispatch it.
- **Suggested fix**: In `_run_steps`, handle `turn.stop_reason == "max_tokens"` explicitly: do not
  return partial text as a final answer — return an explicit "模型输出被 max_tokens 截断" message (or
  raise a typed error) and do not execute tool calls from a truncated turn; for `refusal` keep
  current behavior. Add the stop_reason to the note surfaced to the user.
- **Tests**: Add to `tests/test_review_medium_agent.py`: `ScriptedLLM([LLMTurn(text="半句", stop_reason="max_tokens")])`
  and assert the reply signals truncation (not just "半句"), plus a case with `stop_reason="max_tokens"`
  and a tool_call asserting it is not dispatched.

---

### [MEDIUM] OpenAI-compatible adapter synthesizes tool_call ids only in ToolCall, not in the stored assistant message
- **File**: src/switchboard/agent/openai_compat.py:272-277, 300-320; src/switchboard/agent/loop.py:84-88, 134-152
- **Category**: api-contract
- **Confidence**: high
- **Evidence**:
  ```python
  # _tool_calls_of
  calls.append(ToolCall(id=str(item.get("id") or f"call_{index}"), ...))
  # complete()
  raw = {"role": "assistant", "content": text,
         "tool_calls": message.get("tool_calls") or None, _OWN_MESSAGE: True}
  ```
  `raw["tool_calls"]` keeps the provider's original items, so when the provider omits `id` (or sends
  `null`/non-string), the transcript holds an assistant `tool_calls` entry without `id` while the
  following `role=tool` message uses the synthesized `call_0`. Verified with a script:
  `{'role': 'assistant', 'content': '', 'tool_calls': [{'type': 'function', 'function': {...}}]}`
  followed by `{'role': 'tool', 'tool_call_id': 'call_0', ...}`. Also `loop._tool_use_ids` only
  collects ids where `isinstance(call.get("id"), str)` (loop.py:84-87), so the abort repair does not
  produce tool_results for such calls.
- **Failure scenario**: An OpenAI-compatible endpoint (some local vLLM/Ollama/GLM gateway builds)
  returns `tool_calls[].id = null`/missing. First request's tool result is sent with `tool_call_id:
  "call_0"`, but the preceding assistant message has no matching id -> the provider rejects the next
  request (HTTP 400 "tool_call_id must refer to a preceding tool_call"); every subsequent send
  resends the same broken history, permanently killing the session. If the turn is canceled between
  tool_use and tool_result, `_repair_aborted_transcript` finds no ids (`_tool_use_ids` returns `[]`)
  and leaves an assistant `tool_calls` message with no `tool` response, which OpenAI also rejects.
- **Suggested fix**: Normalize `raw["tool_calls"]` to the exact ids used in `ToolCall` (build raw from
  `calls`: `{"id": c.id, "type": "function", "function": {"name": c.name, "arguments": json.dumps(c.arguments)}}`,
  preserving extra fields if desired). Update `_tool_use_ids` to mirror the same fallback
  (`f"call_{i}"` when id is missing/non-str) so abort repair matches.
- **Tests**: Add an `OpenAICompatLLM` test with an `httpx.MockTransport` returning
  `tool_calls:[{"type":"function","function":{"name":"list_devices","arguments":"{}"}}]` (no id);
  assert the next request's assistant tool_call id equals the following tool message's
  `tool_call_id`, and an abort-between test keeps the transcript pairable.

---

### [MEDIUM] Grant verification runs synchronous SQLite queries on the event loop
- **File**: src/switchboard/scheduling/store.py:669-692; src/switchboard/config.py:555-575; src/switchboard/gateway.py:210-235, 463-478
- **Category**: reliability
- **Confidence**: high
- **Evidence**: `get_write_grant` opens a brand-new `sqlite3.connect` (timeout 10 s, busy_timeout 5 s)
  and runs SELECTs; `_schedule_estop_generation_reader` opens another connection per call. Both are
  invoked synchronously from `_valid_grant`, which is called directly inside async
  `CommandGateway._run_batch` (line 464) / `preview` (line 335) — no `asyncio.to_thread`. This
  contradicts CLAUDE.md ("不要在 `async` 函数里调用阻塞 IO") and runner.py:115's own comment that all
  SQLite access is moved to threads.
- **Failure scenario**: A scheduled task's write reaches `_valid_grant` while another process is in a
  `BEGIN IMMEDIATE` transaction / holds a Windows file lock on `schedules.db`. The awaited write (and
  every coroutine in the server event loop, including SSE and a concurrent `/api/estop` handler)
  stalls for up to 5 s (busy_timeout) or 10 s (connect timeout); even on the happy path every
  grant-checked batch performs two new SQLite connections + queries on the loop.
- **Suggested fix**: Make the verifier async / offload via `await asyncio.to_thread(self._grant_verifier, grant_id)`
  (and the generation reader) inside `_valid_grant` callers, or keep a thread-safe in-memory cache of
  approvals/generation refreshed by the runner and invalidated on approve/cancel/estop.
- **Tests**: Add a test with a fake `store.get_write_grant`/generation provider that sleeps 0.2 s and
  assert an event-loop probe coroutine still advances during `gateway.write(..., grant_id=...)`
  (same pattern as `test_tick_runs_sync_store_io_in_thread_and_does_not_block_loop`).

---

### [MEDIUM] One corrupt schedule row makes claim_due_tasks raise every tick, silently stopping all scheduled tasks
- **File**: src/switchboard/scheduling/store.py:709-710, 287-317, 694-869; src/switchboard/scheduling/runner.py:136, 95-108
- **Category**: reliability
- **Confidence**: high
- **Evidence**: `claim_due_tasks` iterates due rows and calls `self._task_from_row(row)` without any
  per-row isolation; `_task_from_row` does `json.loads(row["action_args"])`,
  `ScheduleKind(row["schedule_kind"])`, `ApprovalStatus(row["approval_status"])`, `_dt(...)`.
  Any `JSONDecodeError`/`ValueError`/`ScheduleError` aborts the whole `BEGIN IMMEDIATE` transaction.
  In `SchedulerRunner.tick`, `claimed = await asyncio.to_thread(self.store.claim_due_tasks, moment)`
  (line 136) is not wrapped in try/except, so `_loop` logs the exception every poll and retries
  forever; no task is claimed. Verified with a script: set one approved due task's `action_args` to
  `'{not-json'`, leave a healthy due task; `claim_due_tasks` raises `JSONDecodeError` and the healthy
  task stays unclaimed (`running_since is None`). This defeats the explicit goal of
  `test_claim_due_tasks_isolates_bad_cron_and_bad_timezone` ("坏 cron/时区不能毒死整个领取事务").
- **Failure scenario**: A row has corrupt/legacy data (hand-edited DB, an earlier schema's
  `action_args`, non-ASCII/invalid enum value, unparsable timestamp). From then on every 5 s tick
  throws before returning any task; all other healthy schedules stop executing (no `missed`/`failed`
  runs are even recorded), and the server log fills with tracebacks.
- **Suggested fix**: Wrap `_task_from_row` per row in try/except inside the loop; for a corrupt row,
  disable it (`enabled=0, next_run_at=NULL`), record a FAILED run with a detail message (reuse
  `_fail_computation`-style handling), and continue with the remaining rows; or pre-filter with
  tolerant per-row parsing. Also catch exceptions around `claim_due_tasks` in `tick` so one bad
  transaction doesn't skip the rest of the tick's bookkeeping.
- **Tests**: Add `test_claim_due_tasks_isolates_corrupt_row`: corrupt one task's `action_args` /
  `schedule_kind`, assert the healthy due task is still claimed and the corrupt one is disabled with
  a FAILED run.

---

### [LOW] OpenAI-compatible adapter drops plain-string assistant messages (content becomes "")
- **File**: src/switchboard/agent/openai_compat.py:88-105; src/switchboard/agent/loop.py:114, 151, 154, 199
- **Category**: correctness
- **Confidence**: high
- **Evidence**: `_convert_assistant` only iterates `content` when it is a list:
  ```python
  for block in content if isinstance(content, list) else []:
      ...
  message = {"role": "assistant", "content": "".join(texts)}
  ```
  For `{"role": "assistant", "content": "..."}` it returns `{"role": "assistant", "content": ""}`
  (verified by script). Such plain-string assistant messages are produced by
  `_repair_aborted_transcript` (`_ABORTED_TURN_TEXT`, loop.py:151/154) and `_append_assistant` (max-steps
  answer, loop.py:199), and by `_assistant_message` when an adapter has no `raw_content` (line 114).
- **Failure scenario**: DeepSeek/Qwen session ends a turn with LLM error or max steps; next turn's
  request contains an assistant message with empty content, so the abort/max-step notice and any
  fallback text disappear from context; some strict gateways reject an assistant message with
  `content: ""` and no tool_calls with HTTP 400, breaking the session.
- **Suggested fix**: At the top of `_convert_assistant`: `if isinstance(content, str): return {"role": "assistant", "content": content}`.
- **Tests**: Unit test `OpenAICompatLLM._build_messages("sys", [{"role":"user","content":"hi"},{"role":"assistant","content":"note"},{"role":"user","content":"x"}])`
  preserves "note".

---

### [LOW] Runner treats an unreadable estop state as an estop and permanently revokes all approved tasks
- **File**: src/switchboard/scheduling/runner.py:122-135; src/switchboard/gateway.py:162-175
- **Category**: reliability
- **Confidence**: medium
- **Evidence**: `gateway._estop_snapshot()` returns `EstopSnapshot(halted=True, ...)` when reading the
  shared `SqliteEstopState` raises (fail-closed for writes). `SchedulerRunner.tick` only sees the
  boolean `self.gateway.halted` and reacts with
  `store.require_reapproval_for_all(actor="scheduler", reason="急停触发，任务授权已失效")`, which
  permanently moves every `APPROVED` task to `NEEDS_REAPPROVAL`.
- **Failure scenario**: A transient read failure on `estop_state.db` (locked/corrupt/disk error) at a
  tick (no actual estop, no estop audit event) causes all unattended approvals to be revoked and
  requires a human to re-approve every task; the same happens on every tick while the read fails.
  Skipping execution during the outage would be the fail-closed behavior without mutating approvals.
- **Suggested fix**: Distinguish "estop latched" from "estop state unavailable" (e.g. have
  `_estop_snapshot` expose an error flag / let the runner call `snapshot()` in a try block): on read
  failure, return without executing tasks but do not mark approvals; only revoke when the shared
  state reports `halted=True` (or when the estop hook actually ran).
- **Tests**: Add a test with a shared estop state whose `snapshot()` raises; assert `tick()` returns
  `[]` and approved tasks remain `APPROVED`.

---

### [LOW] Cron step on a single value (`5/15`) silently means just `5`, unlike Vixie cron
- **File**: src/switchboard/scheduling/cron.py:36-57
- **Category**: api-contract
- **Confidence**: high
- **Evidence**:
  ```python
  if "/" in part:
      base, step_text = part.split("/", 1)
      ...
  ...
  else:
      if not base.isdigit(): ...
      start = end = int(base)
  ...
  values.update(range(start, end + 1, step))
  ```
  Verified: `parse_cron("5/15 * * * *")._minutes == {5}` (Vixie cron treats `5/15` as 5,20,35,50;
  `*/15` gives `{0,15,30,45}`). The module docstring lists `*`, `*/n`, `a`, `a-b`, `a-b/n` but the
  parser neither implements nor rejects `a/n`.
- **Failure scenario**: The agent or user creates `create_schedule(when="5/15 * * * *")` intending
  "every 15 minutes starting at :05" (common crontab idiom); the task is accepted silently and runs
  once per hour at :05. Or `when="30 8/2 * * *"` intending 08:30,10:30,... runs only at 08:30.
- **Suggested fix**: Either reject `a/n` with `ScheduleError` (documented grammar only) or implement
  Vixie semantics: when `/` is present and `base` is a single number, set `end = high` (for
  day-of-week with 7 normalization) before generating the range.
- **Tests**: Add unit tests for `5/15 * * * *` (expected minutes are either rejected or
  `{5,20,35,50}` per chosen semantics), and `30 8/2 * * *`.

---

### [LOW] Weather config allows cache_ttl_s > max_age_s, bypassing the documented max_age bound
- **File**: src/switchboard/weather/config.py:97-98, 136-154; src/switchboard/weather/service.py:242-248, 253-256
- **Category**: correctness
- **Confidence**: high
- **Evidence**: `cache_ttl_s: float = Field(default=600.0, gt=0)`, `max_age_s: float = Field(default=21600.0, gt=0)`
  with only finite validation; no ordering/upper-bound check in `_check_ranges`. `get_weather`
  returns the cached snapshot whenever `_usable(cached, now, cache_ttl_s)` (line 246), independent of
  `max_age_s`; `max_age_s` is only used to validate a freshly fetched snapshot (age≈0) and for the
  failure fallback.
- **Failure scenario**: Operator sets `cache_ttl_s: 86400` while leaving `max_age_s: 3600` (thinking
  it only affects upstream cache). A snapshot fetched at 00:05 local is still served as a normal
  "fresh" cache hit at 10:00 the same local day (10 h > 6 h max_age), so scheduled temperature
  adjustments use weather many hours stale without any warning. Conversely arbitrarily large
  `max_age_s` values pass validation unchanged.
- **Suggested fix**: Add a model validator `if self.cache_ttl_s > self.max_age_s: raise ValueError(...)`
  and reasonable upper bounds (e.g. `le=86400` for both), or clamp the fresh-cache TTL to
  `min(cache_ttl_s, max_age_s)` in `get_weather`.
- **Tests**: Parametrized validation test rejecting `cache_ttl_s > max_age_s`; service test that a
  cached snapshot older than `max_age_s` is not served from the fresh-cache path.

---

### [LOW] Context-overflow auto-recovery only recognizes English Anthropic/OpenAI phrases
- **File**: src/switchboard/agent/session.py:29-37, 61-63, 154-174
- **Category**: reliability
- **Confidence**: medium
- **Evidence**: `_CONTEXT_OVERFLOW_HINTS = ("context length", "context_length_exceeded", "context window",
  "maximum context", "too many tokens", "prompt is too long", "input is too long")` and
  `_looks_like_context_overflow` is a plain substring check on `str(exc).lower()`. For
  `openai_compat`, errors are `f"{model} HTTP {status}: {body[:300]}"`; providers such as DashScope/Qwen
  return messages like "Range of input length should be [1, 129024]" (and other Chinese/local
  providers return localized or differently worded limit errors) which match none of the hints.
- **Failure scenario**: A long DeepSeek/Qwen session exceeds the model context. The provider returns
  HTTP 400 with an unmatched message; `_looks_like_context_overflow` is False, so the handler
  re-raises. The history is never cleared and every subsequent `send()` in that session fails
  (HTTP 502), requiring the user to manually reset/new-session; the recovery logic present at
  session.py:154-174 never executes.
- **Suggested fix**: Broaden recognition: match provider error `code` fields (e.g. JSON body
  `"code": "context_length_exceeded"`), add common phrasings ("input length", "range of input
  length", "tokens", "maximum length", "上下文", "过长"), or treat a 400 from the provider on the
  first LLM call (before any tool result of this turn) as recoverable when the message mentions
  length/token. Keep the existing guard that never replays executed tools.
- **Tests**: Add `test_looks_like_context_overflow_matches_qwen_style_message` and a session test
  with a `ScriptedLLM` raising `LLMError("qwen HTTP 400: {\"error\":{\"message\":\"Range of input length should be [1, 129024]\"}}")`
  followed by a successful reply, asserting history was cleared and retried once.

---

### [LOW] Approve-vs-estop race: approve_task is not atomic with the estop latch and does not re-check halted
- **File**: src/switchboard/scheduling/store.py:450-533; src/switchboard/server.py:1397-1408; src/switchboard/cli.py:502-512; src/switchboard/gateway.py:692-704
- **Category**: concurrency
- **Confidence**: medium
- **Evidence**: HTTP (`if runtime.gateway.halted: raise 409`) and CLI (`if rt.gateway.halted: ...`) check
  the latch before calling `approve_task`. `approve_task` then takes `BEGIN IMMEDIATE`, reads the task,
  reads the *current* `schedule_meta` generation (store.py:509), and writes `APPROVED` with that
  generation. It never checks `halted` or whether the generation advanced between the caller's check
  and its own transaction.
- **Failure scenario**: Ordering: (1) approve handler reads `halted=False`; (2) emergency stop latches
  the shared state and `register_estop` commits (generation G->G+1, existing approved tasks ->
  `needs_reapproval`, halted=1); (3) `approve_task` transaction runs: task is now
  `NEEDS_REAPPROVAL` (allowed to re-approve), generation read is G+1, it writes `APPROVED`,
  `enabled=1`, `next_run_at` and returns success while estop is active. No write happens during the
  halt (gateway rejects while halted), but if `reset` occurs before the scheduler's next poll tick
  observed the halted state (CLI `stop` + CLI `resume` within `poll_interval_s`), the task stays
  `APPROVED` with generation G+1 == schedule_meta and executes after reset without any post-estop
  human approval.
- **Suggested fix**: Pass the estop generation (and/or halted snapshot) observed before approval into
  `approve_task` and verify inside its `BEGIN IMMEDIATE` transaction that the generation is
  unchanged and the shared estop state is not halted (reject with `ScheduleError` otherwise).
  Additionally, have `reset_estop()`/`/api/resume`/CLI resume call `require_reapproval_for_all()` so
  anything approved while halted is invalidated.
- **Tests**: Add a store-level test that runs `register_estop` first and then calls `approve_task`
  with a stale expectation (or with a shared estop state reporting halted) and asserts rejection;
  plus an ordering test for "approve during halted, then reset" asserting no execution.

---

### [LOW] Cancelling a task does not revoke an already-validated grant for the remaining commands of an in-flight batch
- **File**: src/switchboard/scheduling/store.py:535-556; src/switchboard/gateway.py:463-478, 499-513
- **Category**: concurrency
- **Confidence**: medium
- **Evidence**: In `_run_batch`, the grant is validated once (`self._valid_grant(grant_id)` before the
  execution loop). The per-command re-check inside the loop only covers the estop epoch:
  ```python
  if not emergency and (self.halted or self.estop_generation != epoch):
      receipts.append(self._rejected(command, "estop_abort", ...))
      continue
  ```
  `store.cancel_task` sets `approval_status=revoked` in the DB, but that does not change `halted` or
  `estop_generation`.
- **Failure scenario**: A scheduled `set_scene` (or another multi-point skill) is executing with a
  valid grant. After the batch's grant validation succeeds and the first point is written, the
  operator cancels the task (`cancel_task` -> revoked, `get_write_grant` now returns None). The
  remaining commands in the same batch still pass the per-command check (no estop happened) and are
  written to hardware with a revoked authorization (same for an approval that expires mid-batch).
- **Suggested fix**: When the batch was authorized via a grant, re-validate it before each command:
  `grant = self._valid_grant(grant_id)` and if it becomes None, reject remaining commands with a
  dedicated `grant_revoked`/`estop_abort`-style receipt; or pass a `grant` epoch that is bumped on
  cancel/revoke and checked in the loop.
- **Tests**: Add a test with a multi-point scene and a store whose `get_write_grant` returns a valid
  grant for the first call and `None` for the second; assert the second point's receipt is
  `REJECTED` and the device value unchanged.
