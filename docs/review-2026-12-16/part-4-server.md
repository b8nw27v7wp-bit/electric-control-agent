# Part 4 — server.py review (2026-12-16)

Slice reviewed: `src/switchboard/server.py` (full file), plus callers/callees and
`tests/test_server.py`, `tests/test_server_events.py`, `tests/test_security.py`,
`tests/test_review_medium_server_skills.py`.

---

### [HIGH] Settings validation errors echo stored `extra_headers` secrets (and possibly `api_keys`) in HTTP responses
- **File**: src/switchboard/server.py:1047-1052, 1064-1067, 1074-1077, 1125-1128 (root cause src/switchboard/settings.py:418-429, 458-460)
- **Category**: security
- **Confidence**: high
- **Evidence**: The handlers return the raw `str()` of pydantic `ValidationError`s:
  ```python
  # server.py:1051-1052 (same pattern at 1066-1067, 1075-1077)
  except (SettingsError, SecretStoreError) as exc:
      raise HTTPException(status_code=400, detail=str(exc)) from exc
  # server.py:1126-1128
  except Exception as exc:
      return {"ok": False, "error": f"草稿不合法: {exc}", "latency_ms": 0}
  ```
  and `settings._validate_local` wraps the pydantic error as `SettingsError(f"配置未通过校验，未写入: {exc}")` (settings.py:429). In pydantic 2.14, model-level validator errors render `input_value={...full input dict...}`. Verified in the project venv: with a provider whose stored `extra_headers` contains `Authorization: sk-STORED-SECRET-ABC`, `save_provider(d, 'x', {'model': ''})` raises a `SettingsError` whose text contains `'sk-STORED-SECRET-ABC'`; likewise `ProviderConfig.model_validate({'kind':'openai_compat','model':'m','base_url':None,'extra_headers':{'Authorization':'sk-SUPER-SECRET-123'}})` and `LLMConfig.model_validate({... 'api_keys': {'x':'sk-PLAINTEXT-KEY-XYZ'}})` include the secret in `input_value`. `settings_probe` merges the stored spec (including stored `extra_headers`) at server.py:1094/1120 and validates the merged dict at 1126; the PUT/DELETE/default handlers echo the wrapped error from `_validate_local`/`load_llm_config`.
- **Failure scenario**: Stored provider `fake` has `extra_headers: {Authorization: sk-...}` or a plaintext `api_key` in `llm.local.yaml`. `GET /api/settings/providers` correctly returns `"Authorization": "***"`. Then `PUT /api/settings/providers/fake` with `{"model": ""}` (or `{"kind": "openai_compat", "base_url": null}`), or `POST /api/settings/providers/fake/probe` with `{"draft": {"model": ""}}` / `{"draft": {"base_url": null}}`, returns HTTP 400 / 200 `ok:false` whose JSON text contains the stored plaintext secret. This defeats the masking invariant tested by SEC-12.
- **Suggested fix**: Never serialize raw pydantic `ValidationError` text into responses. Format errors from `exc.errors(include_input=False, include_url=False)` (location + msg only), and make `_validate_local` / `load_llm_config` / `settings_probe` raise/return that sanitized form. Also redact any `extra_headers` values in any error detail. Apply to all four settings handlers.
- **Tests**: Add regression tests: create a temp config with a stored sensitive `extra_headers` value (and a legacy plaintext `api_key` in `llm.local.yaml`), then (a) `PUT /api/settings/providers/fake` with `{"model": ""}`, (b) `DELETE`/default requests that trigger validation failure, (c) `POST /api/settings/providers/fake/probe` with invalid draft (`{"model": ""}` and `{"base_url": null}`); assert status is 400/`ok:false` and the secret string is absent from `response.text`. `test_provider_extra_headers_are_masked_in_get_and_put` only covers successful PUT and must be extended with the error paths.

### [MEDIUM] Probe stored-key same-origin guard bypassed by draft `kind` change (or explicit `base_url: null`)
- **File**: src/switchboard/server.py:1096-1124 (callees src/switchboard/agent/factory.py:35-43, src/switchboard/agent/llm.py:136-155)
- **Category**: security
- **Confidence**: high
- **Evidence**:
  ```python
  uses_stored_key = draft.api_key is None and not draft.clear_api_key
  new_base_url = patch.get("base_url")
  if (
      uses_stored_key and api_key and new_base_url is not None
      and new_base_url != spec.base_url
      and not _same_origin(new_base_url, spec.base_url)
  ):
      return {..., "error": "草稿修改了 base_url ..."}
  merged.update(patch)
  ...
  llm = build_one(probe_spec, api_key=api_key)
  ```
  The guard only inspects an explicitly supplied non-`None` `base_url`; it does not consider a `kind` change. `ProviderConfig._check` (settings.py:98-104) only requires `base_url` for `openai_compat`; `kind: "anthropic"` is valid even with no `base_url` or with the old provider's `base_url` still present. `_build_one` for `anthropic` constructs `AnthropicLLM(... api_key=api_key)` and ignores `base_url`; `AnthropicLLM` uses `anthropic.AsyncAnthropic(api_key=...)` whose default endpoint is `api.anthropic.com`.
- **Failure scenario**: Saved provider `fake` is `kind: openai_compat`, `base_url: https://api.deepseek.com/v1`, with stored key `sk-deepseek-...`. `POST /api/settings/providers/fake/probe` with body `{"draft": {"kind": "anthropic"}}` (or `{"draft": {"kind": "anthropic", "base_url": null}}`): `uses_stored_key` is True, `new_base_url` is None, guard is skipped; `merged` has `kind: anthropic`; `build_one` builds `AnthropicLLM(api_key=stored_key)` and sends the stored DeepSeek key as `x-api-key` to `api.anthropic.com` (a different origin). Same via a same-origin `base_url` string plus `kind: anthropic`. This violates the stated SEC-11 invariant "stored key only goes to the saved origin".
- **Suggested fix**: When `uses_stored_key` and `api_key` is set, compute the *effective destination origin* for `probe_spec` (for `anthropic`: the SDK default origin; for `openai_compat`: `base_url`) and refuse unless it matches the effective origin of the saved `spec`. At minimum refuse whenever `patch` contains `kind` != `spec.kind` or `base_url is None`/different unless an explicit new `api_key`/`clear_api_key` is supplied.
- **Tests**: Extend `test_probe_refuses_to_send_stored_key_to_another_origin` / `test_probe_refuses_foreign_origins_for_stored_key`: with stored key, `draft {"kind":"anthropic"}` and `{"kind":"anthropic","base_url":null}` must return `ok:false` and `build_one`/`build_llm` must not be called; explicit new draft `api_key` remains allowed.

### [MEDIUM] `session_for()` TOCTOU: concurrent requests can create duplicate live `SessionState`s for one `session_id`
- **File**: src/switchboard/server.py:817-872, 858-883 (also 749-761)
- **Category**: concurrency
- **Confidence**: high
- **Evidence**:
  ```python
  current = app.state.sessions.get(body.session_id) if body.session_id else None
  if current is not None and current.retire_after_turn:
      current = None
  ...
  if current is None:
      restored = await restore_session(body)   # awaits asyncio.to_thread(store.chats.load)
      if restored is not None:
          return restored, False
      return await new_session(body.provider, body.model), False
  ```
  `restore_session` awaits `asyncio.to_thread(store.chats.load, ...)` (826), then constructs a new `AgentSession` with a fresh `asyncio.Lock` (847-853) and writes `app.state.sessions[record.session_id] = state` (854). Two triggers:
  1. A slow turn is running on session `S` (holding `state_obj.lock`). A settings change calls `_retire_session` and sets `retire_after_turn = True`. A new `/api/chat` for `S` sees `current.retire_after_turn` and treats the session as absent; `restore_session` loads history that does **not** yet contain the in-flight turn, builds a second `SessionState` with the same `session_id = S` and a different lock, overwrites `app.state.sessions[S]`, and runs a second turn concurrently with the first.
  2. After restart, two concurrent `/api/chat` requests with the same historical `session_id` both see `current is None`, both await `store.chats.load`, and both insert separate states for `S`; the second overwrites the first. Both proceed with independent locks.
  In both cases `record_chat` -> `append_turn` does an unsynchronized `load()` + `save()` (history.py:876-885), so one turn overwrites/loses the other turn's transcript, and two LLM calls see divergent contexts.
- **Suggested fix**: Serialize session creation/lookup per `session_id` (e.g., a dict of in-flight futures/tasks keyed by id, or a global `asyncio.Lock` around check-create-insert) and never restore/reopen a session id while an older state for that id still exists (`retire_after_turn`): either wait for the old turn to finish and then restore from fresh history, or reject the request with 409/429, or allocate a new session id. For history writes, guard `append_turn` per session_id (or include a per-session lock around the whole record_chat read-modify-write).
- **Tests**: Add an ASGI test with a blocking fake LLM: start turn A on `S`, trigger provider settings save (retire), issue request B with `session_id=S` while A is still blocked; assert B does not run concurrently on the same `S` (or gets a distinct session id/409), and assert both turns are preserved in history. Add a concurrent restore test (two `asyncio.gather` POSTs with the same historical `session_id`) asserting only one `SessionState` and no lost history turn.

### [MEDIUM] Eviction / config change closes a session before the requesting handler acquires its lock
- **File**: src/switchboard/server.py:730-761, 763-776, 1455-1456
- **Category**: concurrency
- **Confidence**: high
- **Evidence**: `_evict_sessions` selects `if not state.lock.locked()` (738-742) and `_retire_session` treats "lock not locked" as idle (`if state.lock.locked(): ... return`, else pop + `await state.session.aclose()`, 756-761). But `/api/chat` checks out `state_obj` in `session_for()`, then acquires `app.state.chat_semaphore` **before** `state_obj.lock`:
  ```python
  state_obj, reset = await session_for(body)   # server.py:1445
  ...
  async with app.state.chat_semaphore, state_obj.lock:   # server.py:1456
  ```
  A request to an existing idle session `S` that is waiting for the semaphore (4 slow chats saturating `MAX_CONCURRENT_CHATS`) holds a reference to `S` while `S.lock` is still unlocked.
- **Failure scenario**: Four slow chats occupy the semaphore. Request D for existing session `S` gets `state_obj` from `session_for` and blocks on `chat_semaphore`. Meanwhile (a) `PUT /api/settings/providers/...` calls `_drop_sessions` -> `_retire_session(S)` sees `S.lock` unlocked -> pops `S` and awaits `S.session.aclose()`; or (b) a new chat creates a 33rd session -> `_evict_sessions` evicts `S` and closes it. When D acquires the semaphore it calls `state_obj.session.send(...)` on a session whose LLM client was already closed; the turn fails (or, for a hypothetical client that tolerates close, runs concurrently with a replacement for `S`). D also passes a retired session not tracked in `app.state.sessions`.
- **Suggested fix**: Track in-flight requests at `session_for` time (e.g., an `inflight` counter on `SessionState` incremented synchronously before returning, decremented in `finally`) and treat `inflight > 0` like `lock.locked()` in `_evict_sessions`/`_retire_session`; or acquire the session lock before the semaphore, or re-check after acquiring the semaphore that the fetched state is still the current value in `app.state.sessions` and not retired (if not, retry `session_for`).
- **Tests**: Async ASGI test with a gated fake LLM: fill the semaphore with 4 blocked chats, start a 5th chat for session `S`, then call the provider-save endpoint (and separately create enough new sessions to trigger eviction); release the gated LLMs and assert the 5th request either succeeds on a valid live session or fails cleanly without using a closed client, and that no closed session is mutated.

### [MEDIUM] `DELETE /api/history/sessions/{id}` (and SQL delete) closes an in-flight session; the chat turn resurrects the deleted history record
- **File**: src/switchboard/server.py:1624-1642 (1639-1641), 1684-1693, 885-910; src/switchboard/history.py:863-885
- **Category**: correctness | concurrency
- **Confidence**: high
- **Evidence**:
  ```python
  # server.py:1639-1641
  live = app.state.sessions.pop(session_id, None)
  if live is not None:
      await live.session.aclose()
  ```
  This ignores `live.lock.locked()` (unlike `_retire_session`) and does not prevent the in-flight `/api/chat` from later calling `record_chat` -> `store.chats.append_turn`, which is documented "不存在的会话按 `session_id` 新建" and does `record = self.load(session_id) or ChatSession(session_id=session_id)` then `save(record)` (history.py:876-885). The same pattern exists in `history_sql` lines 1684-1693 for any session deleted by raw SQL.
- **Failure scenario**: A chat turn on session `S` is waiting on the LLM. `DELETE /api/history/sessions/S` returns `{"ok": true}` and calls `aclose()` on the LLM client mid-request. The turn then fails (or completes) and the chat handler calls `record_chat(state_obj, ...)`; `append_turn` loads `None`, creates a new `ChatSession(session_id=S)`, and saves the turn. The deleted session reappears in `/api/history/sessions` (with the user message and an error/assistant reply), contradicting the delete contract and the comment at 1638 "避免下一条消息把刚删的记录又写回来". Closing the client mid-use also produces a spurious failure for a request the user did not cancel.
- **Suggested fix**: Reuse the lock-aware retire mechanism (mark the state deleted/retiring, wait for the session lock or let the turn finish, and have `record_chat` skip/not resurrect records deleted during the turn — e.g., maintain a tombstone/generation set or check "still present before record_chat" with a lock). For `history_sql`, perform the same retirement logic instead of blindly popping and closing.
- **Tests**: With a blocking fake LLM and history enabled: start `/api/chat` for `S`, while blocked call `DELETE /api/history/sessions/S`, release the LLM, await the chat response; assert the session does **not** exist in `store.chats.list_sessions()` / `GET /api/history/sessions/S` returns 404, and the in-flight request does not use a closed client. Add an equivalent test deleting via `DELETE FROM chat_sessions` through `/api/history/sql` with `confirm_write=true`.

### [MEDIUM] Concurrent `/api/estop` calls resume the poller too early (`pause_refresh`/`resume_refresh` are not reference-counted)
- **File**: src/switchboard/server.py:1520-1526; src/switchboard/config.py:278-285; src/switchboard/state/poller.py:90-98
- **Category**: safety | concurrency
- **Confidence**: high
- **Evidence**:
  ```python
  # server.py:1521-1526 (estop)
  runtime.pause_refresh()
  try:
      receipts = await runtime.gateway.emergency_stop(actor="web:estop")
  finally:
      runtime.resume_refresh()
      ...
  ```
  `Runtime.pause_refresh`/`resume_refresh` toggle a single boolean in `StatePoller._paused` (`self._paused = True` / `False`).
- **Failure scenario**: Two `/api/estop` requests overlap (double-click or two clients). Request A calls `pause()` (`_paused=True`), Request B also calls `pause()`. A finishes first and calls `resume()` -> `_paused=False` while B's `emergency_stop` is still awaiting device writes/readbacks. The poller's `_tick` (which only checks `if self._paused`) can then issue reads on the shared bus during B's emergency-stop writes, contending for the transport and delaying/perturbing the safety path. The same issue occurs if one estop raises while another is still running (the `finally` still resumes).
- **Suggested fix**: Make pause/resume a depth/lease (e.g., `Runtime.pause_refresh()` increments a counter and returns, `resume_refresh()` decrements and only calls `poller.resume()` at zero; or `async with runtime.paused_refresh():`). Keep it synchronous/non-blocking in the estop path.
- **Tests**: Async ASGI test with a fake `gateway.emergency_stop` gated by an `asyncio.Event`: send two concurrent POST `/api/estop`; complete the first and assert `runtime.poller._paused` is still True (or poller ticks still skipped) until the second completes; then release and assert resumed.

### [MEDIUM] Emergency stop performs synchronous SQLite writes on the event loop with multi-second busy timeouts
- **File**: src/switchboard/server.py:1520-1526 (invokes gateway); callees src/switchboard/gateway.py:673-690, src/switchboard/config.py:544-553/655-662, src/switchboard/estop_state.py:97-102/136-160, src/switchboard/scheduling/store.py:273-275/580-600
- **Category**: safety | reliability
- **Confidence**: high
- **Evidence**: `/api/estop` awaits `runtime.gateway.emergency_stop(...)`, whose first synchronous statement is `self._latch_estop(now, ...)` (gateway.py:675). `_latch_estop` performs, on the event-loop thread before any emergency command is built/dispatched:
  - `self._shared_estop.latch(moment)` -> `sqlite3.connect(..., timeout=5.0)` + `BEGIN IMMEDIATE` (estop_state.py:98-99, 139);
  - `self._estop_hook(...)` -> `store.register_estop(...)` -> `sqlite3.connect(self.path, timeout=10.0)` + `BEGIN IMMEDIATE` (config.py:547-552, store.py:273-275, 585).
  If another connection holds a write lock on either DB, SQLite's busy timeout blocks the event loop for up to 5 s / 10 s before `_write_many` even starts dispatching the emergency commands. A concrete in-process contention source is `/api/schedules/{task_id}/approve` (server.py:1401-1408), which runs `store.approve_task` with `BEGIN IMMEDIATE` in a worker thread (`asyncio.to_thread`) on the same `schedules.db`; another process (CLI `stop`/`schedule` command) holding a write transaction has the same effect. This violates the "急停路径不引入异步等待/不排队" design constraint.
- **Failure scenario**: A scheduler approval or external CLI process is inside a write transaction on `schedules.db`; operator presses `/api/estop`. The event loop thread enters `register_estop`, blocks on `BEGIN IMMEDIATE` until the lock is released (up to 10 s), so the HTTP handler cannot yield to build/dispatch `emergency_stop` commands and all other requests/SSE heartbeats are frozen; emergency stop is delayed by ordinary scheduling/DB activity.
- **Suggested fix**: Keep the emergency-stop critical path free of blocking SQLite waits: use a non-blocking/best-effort latch for the shared state (very short `busy_timeout` or `BEGIN IMMEDIATE` fallback to local latch), move the scheduler revocation hook off the event loop (fire-and-forget `asyncio.to_thread`/task with failure logging; local gateway latch is already set immediately) or cap its wait to a few milliseconds, and avoid holding long SQLite write transactions in `/api/schedules/*/approve` (short transaction already, but do not block estop on it; e.g., perform hook write via a dedicated queue/thread). Add a config knob for hook timeout.
- **Tests**: Simulate contention by opening a SQLite connection on `schedules.db` (and `estop_state.db`) and holding `BEGIN IMMEDIATE`; call `/api/estop` via ASGI while a timer measures time until `gateway.emergency_stop` begins dispatching (or until response); assert dispatch is not blocked for the full busy timeout (with an explicit short timeout policy). Also assert the local latch is set before any DB access so a latch failure still rejects normal writes.

### [MEDIUM] Approval endpoint check-then-act race with emergency stop; approval created during halt can survive revocation and run after resume
- **File**: src/switchboard/server.py:1388-1420 (1397-1408), 1520-1526; callees src/switchboard/scheduling/store.py:450-515, 580-600; src/switchboard/gateway.py:673-690; src/switchboard/scheduling/runner.py:122-134
- **Category**: safety | concurrency
- **Confidence**: medium
- **Evidence**:
  ```python
  # server.py:1397-1408
  if runtime.gateway.halted:
      raise HTTPException(status_code=409, detail="急停闩锁生效中，不能批准定时任务")
  now = utcnow()
  task = await asyncio.to_thread(
      store.approve_task, task_id, ...
      policy_confirm_hash=runtime.policy.confirm_policy_fingerprint(), ...
  )
  ```
  The halt check and the DB approval are not atomic. `approve_task` runs later in a worker thread, reads the current estop generation inside its transaction (`generation = self._estop_generation(conn)`, store.py:509) and stores `approval_estop_generation = generation` (store.py:510-522). `register_estop` (the estop hook) advances the generation and revokes `APPROVED` tasks that exist at that moment (store.py:585-603).
- **Failure scenario**: Request A (`POST /api/schedules/{id}/approve`) passes the `halted` check. Before its worker thread starts the approval transaction, `/api/estop` runs `_latch_estop`: local latch set, `register_estop` advances generation G -> G+1 and revokes currently approved tasks (the task is not approved yet, so nothing happens to it). Then `approve_task`'s transaction reads generation G+1 and sets the task to `APPROVED` with `approval_estop_generation = G+1`. The halt hook has already run, so the task is not revoked. If the operator calls `/api/resume` before the next scheduler tick (poll interval default 5 s, `runner.tick` only checks `self.gateway.halted` at line 122), the scheduler sees `halted == False`, generation G+1 matches the stored approval, and executes a task that was approved while the emergency-stop latch was active (the API contract says approval is forbidden then). If the scheduler tick does run during the halt it will mark approvals for reapproval, but the fast-resume path skips that.
- **Suggested fix**: Make the check and approval atomic with respect to estop: capture `expected_gen = runtime.gateway.estop_generation` (and `runtime.gateway.halted`) before awaiting, pass it to `store.approve_task` so the inside-transaction check rejects if `estop_generation != expected_gen` or halted changed; or after `approve_task` returns, re-check `runtime.gateway.halted`/`estop_generation != before` and immediately `mark_needs_reapproval`/cancel the approval and return 409. Also ensure the estop hook revocation and approval share the same generation snapshot semantics (e.g., store reads halted from shared estop DB in the same transaction or an atomic epoch counter in `schedules.db` owned by both paths).
- **Tests**: Deterministically simulate by monkeypatching `store.approve_task` to wait on an event: start approve request, run `/api/estop` (and optionally `/api/resume`), release approve; assert the response is 409 (or the task ends up `NEEDS_REAPPROVAL`/not `APPROVED`), and then call `runner.tick()` and assert the task is not executed. Existing SEC-29 tests cover static generation changes, not this interleaving.

### [MEDIUM] Lifespan cleanup is skipped if setup fails before `yield` or if one cleanup step raises
- **File**: src/switchboard/server.py:547-607 (setup 569-593; `try` begins at 594; finally 596-607)
- **Category**: reliability
- **Confidence**: high
- **Evidence**:
  ```python
  await runtime.start()
  history_task: asyncio.Task[None] | None = None
  if runtime.history is not None:
      history_task = asyncio.create_task(_sample_history(), ...)
  scheduler_runner: SchedulerRunner | None = None
  if runtime.scheduler_store is not None:
      await asyncio.to_thread(runtime.scheduler_store.recover_interrupted_runs, now=utcnow())
      scheduler_runner = SchedulerRunner(...)
      await scheduler_runner.start()
  app.state.scheduler_runner = scheduler_runner
  try:
      yield
  finally:
      if scheduler_runner is not None:
          await scheduler_runner.stop()
      if history_task is not None: ...
      broadcaster.close()
      for state in list(app.state.sessions.values()):
          await state.session.aclose()
      app.state.sessions.clear()
      await runtime.stop()
  ```
  Everything before `try:` (line 594) is unprotected: if `recover_interrupted_runs` or `scheduler_runner.start()` raises, the generator raises before entering `try`, so `history_task` is never cancelled, `runtime.stop()` is never called (poller/audit writer/device connections remain open, `runtime._started` stays True), and the broadcaster listener added to `runtime.shadow` (531) is not removed. Inside `finally`, cleanup calls are sequential without nested protection: if `scheduler_runner.stop()` raises, or one `state.session.aclose()` raises, the remaining sessions are not closed and `runtime.stop()` is skipped (device connections/audit leak until process exit). `lifespan` failure tests only cover the pre-runtime `RuntimeError` at line 550.
- **Failure scenario**: `scheduler_runner.start()` raises (e.g., store error or injected failure) during app startup. The ASGI app fails to start (expected), but the already-started poller/audit writer/history sampler continue running in the event loop / target threads, and device transports stay connected. Similarly, an exception from one session's `aclose()` during normal shutdown leaves runtime resources stopped neither for other sessions nor for devices/audit.
- **Suggested fix**: Use `contextlib.AsyncExitStack` (push `runtime.stop`, broadcaster close, history task cancel, session closes, scheduler stop as callbacks immediately after each resource is created) so every acquired resource is released in reverse order on both startup and shutdown failures; isolate each close with `try/except` + logging. Start the `try` before `runtime.start()` or push callbacks as each step succeeds.
- **Tests**: Add tests that monkeypatch `scheduler_runner.start`/`recover_interrupted_runs` to raise and assert `runtime.stop` was called / `runtime._started` is False / no pending tasks remain; and a test where one session's `aclose()` raises during shutdown asserting the remaining sessions, broadcaster, and `runtime.stop` still run.

### [LOW] `/api/chat` returns arbitrary internal exception text to the client (and stores it in history)
- **File**: src/switchboard/server.py:1455-1483 (1464-1472, 1473-1483), 885-910
- **Category**: security | api-contract
- **Confidence**: high
- **Evidence**:
  ```python
  except Exception as exc:  # noqa: BLE001 - 返回给界面而不是崩服务
      await record_chat(state_obj, body.message, f"{type(exc).__name__}: {exc}", role="error", reset_transcript=reset)
      raise HTTPException(
          status_code=500, detail=f"{type(exc).__name__}: {exc}"
      ) from exc
  ```
  Unlike unhandled errors routed through `_internal_error` (716-726), this path explicitly serializes `{type_name}: {str(exc)}` into the JSON response and into the history DB. `LLMError` detail (`str(exc)`, line 1472) also passes through; adapters include upstream response text (`agent/llm.py` preserves `str(exc)` from the SDK). The `test_internal_errors_do_not_leak_tracebacks` test only exercises `/api/state`, so this path is untested.
- **Failure scenario**: A tool/skill/internal error inside `AgentSession.send` raises e.g. `OSError`/`sqlite3.Error`/`KeyError` with a local filesystem path, config detail, or upstream response containing sensitive data; the client gets HTTP 500 JSON with the full exception message (and the text is persisted to `chat_messages` shown in the UI). This is exactly the info-leak class SEC-22 aims to prevent.
- **Suggested fix**: Log the exception with `logger.exception` server-side and return a fixed generic detail (`{"detail": "内部错误"}`) for non-LLM exceptions; for `LLMError`, return a sanitized message (or map only known categories), and store a generic error text in history (or keep detailed error only server-side). Do not include exception class/message in HTTP responses.
- **Tests**: Monkeypatch `AgentSession.send` (or the fake LLM) to raise `RuntimeError("internal detail /srv/secret/path")`; assert `/api/chat` returns 500 and the response text and stored history message do not contain the internal path/detail.

### [LOW] Malformed `Origin` or draft `base_url` causes unhandled `ValueError` -> 500 in auth middleware/probe
- **File**: src/switchboard/server.py:248-262 (`_same_origin`), 653-668 (`_origin_allowed`)
- **Category**: correctness | api-contract
- **Confidence**: high
- **Evidence**: `_origin_allowed` calls `urlsplit(origin)` then accesses `parts.hostname`/`parts.port` (663) without catching `ValueError`; `_same_origin` accesses `a.port`/`b.port` (256-257) with the same issue. Verified with Python 3.11: `urlsplit("http://127.0.0.1:abc").port` raises `ValueError("Port could not be cast...")`, `urlsplit("http://127.0.0.1:99999").port` raises `ValueError("Port out of range 0-65535")`, and `urlsplit("http://[::1")` raises `ValueError("Invalid IPv6 URL")`. In `_auth` (674-702), `_origin_allowed` is called outside any try/except for state-changing `/api` requests; in `settings_probe`, `_same_origin(new_base_url, spec.base_url)` is called with untrusted draft `base_url` before `ProviderConfig` validation.
- **Failure scenario**: A cross-origin request `POST /api/estop` with header `Origin: http://127.0.0.1:abc` (or `http://[::1`) raises inside `_auth`, returns a generic 500 instead of 403 (and logs an internal exception). Similarly, `POST /api/settings/providers/fake/probe` with `{"draft":{"base_url":"https://x.invalid:abc/v1"}}` while a stored key exists raises `ValueError` from `_same_origin` -> 500 instead of `{"ok": false, ...}`. No auth bypass occurs (request is rejected), but status codes/contract are wrong and malformed input can be used to generate 500 noise.
- **Suggested fix**: Wrap parsing in `try: ... except ValueError: return False` in both `_same_origin` and `_origin_allowed` (including `parts.hostname` and `parts.port` access), and validate draft `base_url`/`provider` URL syntax before the same-origin check (returning `ok:false` on invalid URL).
- **Tests**: Add parameterized tests: `Origin` values `http://127.0.0.1:abc`, `http://127.0.0.1:99999`, `http://[::1`, `http://[bad]:8080` on `POST /api/estop` must return 403 (not 500); probe with malformed `base_url` and stored key must return 200 + `ok:false` without calling `build_one`.

### [LOW] Test-only `testserver` host is permanently in the production loopback Host allowlist
- **File**: src/switchboard/server.py:620-627 (623)
- **Category**: security
- **Confidence**: medium
- **Evidence**:
  ```python
  allowed_hosts = {"127.0.0.1", "localhost", "::1", "testserver"}
  ```
  This allowlist is used for all loopback deployments (`loopback and _hostname(request.headers.get("host", "")) not in allowed_hosts`, 691), not only for Starlette's `TestClient`. `testserver` is the synthetic host used by TestClient tests, not a production local address.
- **Failure scenario**: On a developer/enterprise machine whose DNS search suffix or hosts file resolves the single-label name `testserver` to 127.0.0.1 (or via DNS poisoning/rebinding of that single-label name), a browser page at `http://testserver:<port>` passes the Host allowlist; combined with `_origin_allowed` accepting any allowed host plus matching Host port (664-667), DNS-rebinding/CSRF protection is widened unnecessarily. Low likelihood, but the allowlist comment says only local aliases should be accepted.
- **Suggested fix**: Keep `testserver` only in tests (e.g., allow configuring extra hosts, or pass a `testing=True` flag from TestClient fixtures; or have tests send `Host: 127.0.0.1` via `base_url="http://127.0.0.1"`). Default production allowlist should be only `{"127.0.0.1", "localhost", "::1"}`.
- **Tests**: Iterate existing tests (they use `base_url="http://testserver"`); add a production-default test asserting `Host: testserver` is rejected 400 unless an explicit test flag is enabled.

### [LOW] Request-model validation gaps: several models allow unknown fields and unbounded strings (reflection/DoS amplification)
- **File**: src/switchboard/server.py:285-299 (`ConfirmRequest`, `SeedRequest`, `FaultRequest`), 340-343 (`ProbeRequest`), 346-348 (`DefaultProviderRequest`), 358-361 (`ScheduleApproveRequest`), 302-327 (`ProviderEditRequest` string fields)
- **Category**: api-contract | security
- **Confidence**: high
- **Evidence**: Only `ChatRequest`, `ProviderEditRequest`, `RenameSessionRequest`, and `SqlRequest` set `model_config = ConfigDict(extra="forbid")`. `ConfirmRequest.token` has no `max_length`; `SeedRequest.device`/`point` have no length limits; `DefaultProviderRequest.name` has `min_length=1` but no max; `ScheduleApproveRequest`, `ProbeRequest`, and `FaultRequest` accept unknown fields silently. `ProviderEditRequest` bounds `model`/`base_url`/`api_key_env`/`effort` only by the 1 MiB body cap; `settings_probe` errors/validation messages and `save_default`'s `SettingsError` can reflect long inputs (e.g. `save_default` formats `没有 provider {name!r}；已配置: ...`, server.py:1074-1077 -> settings.py:607-612). SEC-19's claim "塞未知字段、错误类型、非法枚举... 422，不静默接受" only covers chat/sql/fault mode; typos like `approved_by` in `/api/schedules/{id}/approve` are silently replaced by the default `"web"`.
- **Failure scenario**: Client posts `{"approved_by": "alice", "typo_field": ...}` to `/api/schedules/{id}/approve` -> typo silently ignored, audit actor recorded as `web`; posts `{"device":"fresh_air_plant","point":"x","value":1,"extra":...}` to `/api/mock/seed` -> silently accepted; posts a ~1 MiB `name` to `/api/settings/default` -> `save_default` puts the entire reflected name into a 400 `detail` (response amplification within/beyond body limit; similarly `token`/device strings look up and reflect). This contradicts the documented `extra="forbid"` policy in F-03 and the unknown-field test coverage.
- **Suggested fix**: Add `model_config = ConfigDict(extra="forbid")` to `ConfirmRequest`, `SeedRequest`, `FaultRequest`, `ProbeRequest`, `DefaultProviderRequest`, `ScheduleApproveRequest`; add reasonable `max_length` bounds (`token`, `device`, `point`, `name`, `api_key_env`, `base_url`, `effort`, `model`, `extra_headers` key/value sizes); avoid echoing unbounded user input in error details (truncate/escape names in `SettingsError` messages or return fixed messages).
- **Tests**: Parameterize `test_request_models_reject_unknown_fields_and_wrong_types` across all `/api` models and endpoints (`/api/confirm`, `/api/mock/seed`, `/api/schedules/{id}/approve`, `/api/settings/providers/{name}/probe`, `/api/settings/default`) asserting 422 for unknown fields and over-limit lengths (2-3 boundary cases each).
