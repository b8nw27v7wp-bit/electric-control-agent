# Part 8 — frontend review (2026-12-16)

Slice reviewed: `frontend/src/*.ts`, `frontend/src/composables/*.ts`,
`frontend/src/components/*.vue`, `frontend/src/App.vue`, `frontend/src/main.ts`
(all files), plus `frontend/tests/*.ts`, and the touched endpoints in
`src/switchboard/server.py` (`/api/state`, `/api/events`, `/api/devices`,
`/api/models`, `/api/scenes`, `/api/chat`, `/api/confirm`, `/api/estop`,
`/api/resume`, `/api/audit`, `/api/history/*`, `/api/settings/*`, `/api/mock/*`).
`npx vitest run` in `frontend/` passes 15 files / 84 tests at review time.

---

### [HIGH] Global 20s `api()` timeout aborts long-running `/api/chat` / probe / scene requests after the server may already have executed writes
- **File**: frontend/src/api.ts:15-25 (line 23), frontend/src/composables/useSwitchboard.ts:524-531, frontend/src/composables/useSettings.ts:87-93
- **Category**: reliability
- **Confidence**: high
- **Evidence**: `api()` unconditionally attaches a 20s timeout when the caller does not pass `signal`:
  ```ts
  // frontend/src/api.ts:20-25
  const response = await fetch(path, {
    ...options,
    // 没有超时的话，一次永不返回的 /api/state 会让后续定时刷新全部静默跳过。
    signal: options.signal || AbortSignal.timeout(20000),
    headers,
  })
  ```
  Neither `sendChat` (`useSwitchboard.ts:524-531` posts `/api/chat` with only `method`/`body`), `runScene` (`useSwitchboard.ts:412-414`), `confirmPending` (`useSwitchboard.ts:438-441`) nor `useSettings.probe` (`useSettings.ts:90-93` posts `/api/settings/providers/{name}/probe`) passes a `signal`. On the server side, chat runs a full agent turn (LLM client timeout is 60s per call — `src/switchboard/agent/openai_compat.py:142` — and a turn can contain multiple LLM/tool rounds), and `/probe` explicitly allows `min(probe_spec.timeout_s, 45.0)` seconds (`server.py:1158-1164`). The timeout comment says it exists only to protect `/api/state` polling.
- **Failure scenario**: A chat turn that calls tools (e.g. write+readback of several points) and then takes 25s until the final LLM reply. At t=20s the browser aborts the fetch; `sendChat` catches the abort, appends an error bubble (`The operation was aborted due to timeout`), and clears `chatBusy`. The server continues the turn, may have already applied gateway writes, writes the turn to history, stores any `pending` confirmations in `state_obj.pending`, and returns a 200 to a closed connection. The UI never receives the reply or confirm tokens, shows a failure although commands succeeded, and a user retry can repeat the command/context. For probe: a provider that answers in 25s is shown as `探测失败: ...timeout` even though the server probe succeeds at 25s (server limit 45s).
- **Suggested fix**: Keep the default 20s timeout only for polling/read endpoints, and allow/apply a long timeout for long operations: e.g. `api(path, { ..., timeoutMs })` with `signal: options.signal ?? (timeoutMs > 0 ? AbortSignal.timeout(timeoutMs) : undefined)`; call `/api/chat` and `/api/scenes/{name}` and `/api/settings/.../probe` with a timeout >= server max (e.g. 120_000 ms / 60_000 ms for probe) or no client timeout, and/or have the backend accept/stream a request id. Do not report a timeout as "request failed" for writes without telling the user the server may still execute the turn.
- **Tests**: Add a test using fake timers / a fetch mock that never resolves: assert `/api/chat` and `/api/settings/.../probe` calls do not use `AbortSignal.timeout(20000)` (or use the extended timeout), while `/api/state` still uses 20s. `frontend/tests/api.test.ts` currently only asserts the 20s default.

---

### [HIGH] Settings form round-trips masked `extra_headers` (`"***"`) and overwrites the real stored credential on save
- **File**: frontend/src/settingsForm.ts:50-52, 132, 205-207 (UI: frontend/src/components/SettingsDialog.vue:287-294); server contract: src/switchboard/server.py:240-245, 1014, 1048-1050
- **Category**: security
- **Confidence**: high
- **Evidence**: `GET /api/settings/providers` returns sensitive `extra_headers` values masked to `"***"`:
  ```python
  # server.py:240-245
  def _mask_headers(headers):
      return {key: (_MASK if _is_sensitive_header(key) else value) for key, value in headers.items()}
  # server.py:1014
  "extra_headers": _mask_headers(spec.extra_headers),
  ```
  The frontend treats that masked dict as the editable value and as the diff baseline:
  ```ts
  // settingsForm.ts:50-52
  extraHeaders: Object.keys(provider.extra_headers).length
    ? JSON.stringify(provider.extra_headers, null, 2)
    : '',
  // settingsForm.ts:132
  extra_headers: parseHeaders(form.extraHeaders),
  // settingsForm.ts:205-207
  if (form.extraHeaders.trim() !== base.extraHeaders.trim()) {
    out.extra_headers = full.extra_headers
  }
  ```
  `save_provider` writes the patch into `llm.local.yaml` verbatim (`overlay.update(patch)`, then `_commit_local`; `server.py:1048-1050`). Nothing unmasks or preserves the original secret.
- **Failure scenario**: Provider `gw` has `extra_headers: {Authorization: "Bearer sk-real", "X-Title": "a"}`. GET returns `{"Authorization":"***","X-Title":"a"}`; the textarea shows `"***"`. The user changes `X-Title` to `"b"` and clicks 保存. PUT body is `{"extra_headers":{"Authorization":"***","X-Title":"b"}}`, which is saved to `llm.local.yaml`; all subsequent LLM calls send `Authorization: ***` and fail with 401. The real credential is silently destroyed and cannot be recovered from the UI. Clicking 测试连接 after editing a header likewise sends the masked value as the probe header and fails authentication.
- **Suggested fix**: Never submit the mask as a value. Either (a) have the server return masked headers separately (e.g. `extra_headers_masked` plus which keys are masked) and return/accept only non-sensitive headers, or (b) in `diffFromForm`/probe draft construction, merge the edited headers over the original `provider.extra_headers` for every key whose edited value equals the server mask (`"***"`) and whose original value exists (and reject/ignore a user-supplied literal `"***"`), sending the original secret back unchanged. The display should also mark masked placeholders so users know they are not the real value.
- **Tests**: Add a SettingsDialog/settingsForm regression: provider with `extra_headers: {Authorization: "***", "X-Title": "a"}` (masked GET response), edit `X-Title` to `"b"` and save; assert PUT body keeps the original `Authorization` value (or omits it with a server-side merge) and never contains `"***"`. Also test probe with an edited non-sensitive header.

---

### [MEDIUM] SSE stream that goes silent (half-open connection) never triggers the 1s polling fallback or reconnect
- **File**: frontend/src/composables/useSwitchboard.ts:49, 214-223, 282-317
- **Category**: reliability
- **Confidence**: high
- **Evidence**: The liveness window is only checked by the telemetry sample ticker, which simply returns without doing anything:
  ```ts
  // useSwitchboard.ts:49
  const STREAM_LIVENESS_MS = 20000
  // useSwitchboard.ts:217-222
  sampleTimer = window.setInterval(() => {
    if (!running || !sseActive) return
    if (Date.now() - lastStreamActivity > STREAM_LIVENESS_MS) return
    if (!devices.value.length) return
    devices.value = devices.value.slice()
  }, TELEMETRY_SAMPLE_MS)
  ```
  The reader loop blocks on `await reader.read()` with no timeout (`useSwitchboard.ts:285-294`). While the stream is half-open, `eventController` is non-null so `connectEvents()` retries cannot start, `sseActive` stays `true`, and polling remains at `SSE_RECONCILE_MS` (5s) because `startPolling(SSE_RECONCILE_MS)` was set on connect (`useSwitchboard.ts:276`). The `finally` that would restore 1s polling and schedule a retry only runs after `reader.read()` returns or rejects (`useSwitchboard.ts:298-317`). Note also that its retry condition is `if (running && !controller.signal.aborted)`, so simply aborting the controller from a watchdog would suppress the retry unless that condition is adjusted.
- **Failure scenario**: Wi-Fi drops or the server stalls without sending TCP FIN after the SSE connection was established (no `: ping` for >20s). The sample ticker stops collecting telemetry samples after 20s (so the power/energy charts gap), but the client never enters the 1s polling fallback and never reconnects; `/api/state` keeps being polled at 5s indefinitely, so `halted`/`audit_degraded`/quality/value updates are delayed up to 5s and the SSE stream is never re-established. This contradicts the documented "断线回退 1s 轮询" behavior (`CLAUDE.md` M6 / C9).
- **Suggested fix**: Add a watchdog (can reuse the 1s sample timer): when `sseActive && Date.now() - lastStreamActivity > STREAM_LIVENESS_MS`, mark the stream as failed, clear `eventController`, abort the old controller, set `sseActive = false`, call `startPolling()` (1s), and schedule `connectEvents()` with the existing backoff — do not rely on the aborted-controller `finally` path to restart polling/retry. Alternatively reject a promise race around `reader.read()` with a liveness timeout and reset lastStreamActivity in the hang handler.
- **Tests**: Extend `frontend/tests/reviewTelemetry.test.ts`: open a stream that emits `hello` and then never sends bytes; advance fake timers past `STREAM_LIVENESS_MS`; assert (a) polling interval returns to 1s (state calls increase more often than every 5s), (b) a reconnect attempt for `/api/events` is scheduled, and (c) telemetry sampling stops while the stream is dead. Current tests only cover a silent stream with polling *failing* and never assert fallback/reconnect.

---

### [MEDIUM] Aggregated heatmap rows hide stale/error readings as "无读数" instead of "读取失败/异常"
- **File**: frontend/src/components/AnalyticsSidebar.vue:90-108, 110-132; frontend/src/components/HeatmapPanel.vue:33-39, 49-64, 67-80
- **Category**: correctness
- **Confidence**: high
- **Evidence**: Aggregate cells intentionally return null value plus `quality: 'stale'` when any member is not good:
  ```ts
  // AnalyticsSidebar.vue:102 (countCell) and :122/:130 (meanCell)
  if (cell.quality !== 'good') return { value: null, quality: 'stale' }
  ...
  return count ? { value: sum / count, quality: 'good' } : { value: null, quality: 'stale' }
  ```
  But `HeatmapPanel` checks `value === null` before checking `quality` in every display path:
  ```ts
  // HeatmapPanel.vue:33-36
  function cellClass(row, sample) {
    const cell = cellOf(row, sample)
    if (!cell || cell.value === null || cell.value === undefined) return 'heat-empty'
    if (cell.quality !== 'good') return 'heat-bad'
  // :53-56 (cellTitle) returns "无读数" before the quality suffix; :70-71 (latestText) returns '—'
  // :79 (latestBad) requires cell.value !== null
  ```
  Server `/api/state` and SSE retain the previous numeric value when quality becomes stale, so raw point rows take the `heat-bad` branch, while every aggregate row (18 rows) maps any stale/error reading to `heat-empty`; the doc comment at `AnalyticsSidebar.vue:90` explicitly promises "任一台读数异常时该格标为异常，不假装全部正常" and the UI legend says quality != good uses the red striped swatch.
- **Failure scenario**: A chiller loses communication; shadow readings for `chiller_plant.chiller_1_run` become `quality: 'stale'` (value retained true). The aggregated "冷水机组运行" cell returns `{value: null, quality: 'stale'}`; the heatmap paints gray "无读数" (not red striped `heat-bad`), the hover title says "无读数" with no quality, the row's latest text shows "—" instead of "异常", and `latestBad` is false so the red label style is not applied. An operator cannot see from the aggregated run/fault rows that the data is stale or failed. (The actual member quality, e.g. `error` vs `stale`, is also lost because both functions hardcode `'stale'`.)
- **Suggested fix**: In `HeatmapPanel`, inspect quality before null value (distinguishing genuine never-read `unknown` with null from `stale`/`error`), e.g. `if (cell && cell.quality !== 'good' && cell.quality !== 'unknown') return 'heat-bad'`, include `cell.quality` in `cellTitle` even when value is null, and make `latestText`/`latestBad` treat a non-good cell as `异常`/bad regardless of null value. Alternatively preserve the last computed count/mean on the aggregate cell with `quality: 'stale'` and propagate the real member quality instead of hardcoding `'stale'`.
- **Tests**: Add a `groupedSidebar` test with one unit `quality: 'stale'` and one `quality: 'good'`: assert the aggregate heat cell has class `heat-bad` (not `heat-empty`), the `.heat-now` text is `异常` with `is-bad`, and the hover title contains the quality. Current tests only use `quality: 'good'`.

---

### [MEDIUM] `/api/state` polling replaces `devices` wholesale and can overwrite a newer SSE `state` event with stale values
- **File**: frontend/src/composables/useSwitchboard.ts:160-178 (line 166), 240-258 (lines 252-257)
- **Category**: concurrency
- **Confidence**: medium
- **Evidence**: Poll responses assign the whole snapshot:
  ```ts
  // useSwitchboard.ts:164-167
  const data = await api<StateResponse>('/api/state')
  setConnection('已连接', 'ok')
  devices.value = data.devices
  ```
  while SSE events mutate the same ref via immutable point updates:
  ```ts
  // useSwitchboard.ts:252-256
  devices.value = applySnapshot(devices.value, readings as ReadingEvent[])
  } else if (frame.event === 'state') {
    devices.value = applyReading(devices.value, payload as ReadingEvent)
  }
  ```
  There is no ordering/version check between the in-flight `/api/state` request and SSE changes that arrive after the server generated the state response. With SSE connected, polling only reconciles every 5s (`SSE_RECONCILE_MS`).
- **Failure scenario**: `/api/state` is requested (e.g. by the 5s reconcile handler or `refreshState()` after another action); the server reads shadow state while point X is still false and sends the response. Before the response reaches the client, a write from another client/scheduler/skill changes X to true and the SSE `state` event arrives and is applied (`devices.value` shows true). The earlier `/api/state` response then resolves and overwrites `devices.value` with X=false. Because SSE only pushes changes, no new event is sent for X; the UI shows the wrong value (and stale telemetry sample) until the next 5s reconcile (or longer if polling fails).
- **Suggested fix**: When merging a `/api/state` response, do not clobber a point whose current `read_at` is newer than the state reading's `read_at` (or keep a monotonic sequence/version on state responses and SSE events); merge per point rather than replacing the array. At minimum, preserve points whose current reading timestamp is newer than the poll's and only take `halted`/`audit_*`/`poller` from the poll.
- **Tests**: Add a `switchboard.test.ts` test where `/api/state` returns a deferred promise; deliver an SSE `state` event for `relay_1: true`; then resolve the state response containing `relay_1: false`; assert the newer SSE value remains (or that the state response is ignored for that point). Existing SSE tests resolve state synchronously before events.

---

### [LOW] Newly added (unsaved) provider cannot be deleted: DELETE hits the server and fails, leaving the card stuck
- **File**: frontend/src/components/SettingsDialog.vue:63-102 (lines 74-99), 150-162; server contract: src/switchboard/server.py (src/switchboard/settings.py:579-581)
- **Category**: correctness
- **Confidence**: high
- **Evidence**: `addProvider()` pushes a placeholder into the provider list with `persisted[name] = false` and `removable: true`:
  ```ts
  // SettingsDialog.vue:74-99
  forms[name] = emptyForm()
  persisted[name] = false
  settings.providers.value.push({ name, ..., removable: true, ... })
  ```
  `onDelete` always calls the server:
  ```ts
  // SettingsDialog.vue:150-162
  async function onDelete(provider: ProviderSettings): Promise<void> {
    const confirmed = window.confirm(...)
    if (!confirmed) return
    if (await settings.deleteProvider(provider.name)) {
      delete forms[provider.name]; delete clearKey[provider.name]; delete persisted[provider.name]
      ...
    }
  }
  ```
  `delete_provider` raises `SettingsError(f"没有可删除的 provider {name!r}")` when the name is not in `llm.local.yaml`, which the server maps to HTTP 400 (`server.py:1062-1067`). The placeholder only exists in local component state.
- **Failure scenario**: User clicks 添加 for `my-gateway`, does not want it after all, clicks 删除 and confirms. DELETE `/api/settings/providers/my-gateway` returns 400 "没有可删除的 provider"; `useSettings.deleteProvider` catches and sets `settings.error`, returns false, and the card remains in the settings list for the rest of the session (reload is required to clear it). Same flow can also show the unsaved placeholder as an option in the 默认模型 select and make `onDefault` fail with 400.
- **Suggested fix**: In `onDelete`, if `!persisted[provider.name]`, remove `forms[name]`, `clearKey[name]`, `persisted[name]` and splice the placeholder out of `settings.providers.value` locally without calling the server (or hide/disable the delete button and exclude placeholders from the default select until saved).
- **Tests**: Add a `settingsDialog.test.ts` case: add provider `fresh`, click 删除, confirm; assert no DELETE request is sent (or if sent, a local removal occurs), the card is gone, and no error is displayed. Existing test only covers deletion of a persisted provider.

---

### [LOW] ChatPanel history `<select>` stays on the failed selection when `openHistorySession` fails
- **File**: frontend/src/components/ChatPanel.vue:69-72, 146-161; frontend/src/composables/useSwitchboard.ts:381-408 (catch 405-407)
- **Category**: correctness
- **Confidence**: medium
- **Evidence**: The history select is a controlled select bound to `sessionId`, but the change handler does not revert the DOM on failure:
  ```ts
  // ChatPanel.vue:69-72
  function selectHistory(event: Event): void {
    const id = (event.target as HTMLSelectElement).value
    if (id) emit('openHistory', id)
  }
  // ChatPanel.vue:146-148
  <select id="history" :value="sessionId ?? ''" ... @change="selectHistory">
  ```
  `openHistorySession` only shows a toast on failure and leaves `sessionId` unchanged:
  ```ts
  // useSwitchboard.ts:405-407
  } catch (error) {
    showToast(`读取历史失败：${(error as Error).message}`, true)
  }
  ```
  Because `sessionId` and all other ChatPanel props stay unchanged, Vue does not re-patch the `<select>` value (the parent App re-renders for the toast, but ChatPanel props are unchanged, so `patchDOMProp` is not re-run on the select). The browser keeps displaying the failed session as selected while the actual `sessionId` and shown messages are still the previous session.
- **Failure scenario**: User viewing session A selects session B from 历史; GET `/api/history/sessions/B` fails (404 after deletion in another tab, or network error). Toast "读取历史失败：…" appears, messages remain session A, but the dropdown now displays session B (and `currentSession` is B) even though no switch occurred; pressing 重命名/删除 then acts on session A while the dropdown says B, and re-selecting A does not fire `change` because A is not the displayed value.
- **Suggested fix**: Reset `(event.target as HTMLSelectElement).value = props.sessionId ?? ''` in `selectHistory` before/after emitting, or mirror `props.sessionId` back on failure/re-render (e.g. bump a `key` or watch `sessionId` and re-sync the element), and disable the select while `openHistorySession` is in flight.
- **Tests**: Add a ChatPanel/useSwitchboard test: mount with `sessionId='A'`, make GET for session B reject, dispatch change to B, await; assert the select element's `.value` is still `'A'` (or that after failure it reverts). No current test covers failed history selection.

---

### [LOW] DevicePanel group summary counts stale/unknown readings as `运行` / `故障` without any quality indication
- **File**: frontend/src/grouping.ts:139-142; frontend/src/components/DevicePanel.vue:103-124
- **Category**: correctness
- **Confidence**: high
- **Evidence**: `groupPoints` counts purely by boolean value and ignores quality:
  ```ts
  // grouping.ts:141-142
  const running = units.filter((unit) => unit.roles.run?.value === true).length
  const faults = units.filter((unit) => unit.roles.fault?.value === true).length
  ```
  The DevicePanel summary and group rows render those counts with no stale/unknown marker (only `faults > 0` gets the red class):
  ```html
  <!-- DevicePanel.vue:106-110, 116-124 -->
  <span>运行 {{ row.summary.running }}</span>
  ...
  <span v-if="group.hasRun" class="group-stat">运行 {{ group.running }}</span>
  ```
  This is inconsistent with the heatmap aggregate, which treats any member with `quality !== 'good'` as abnormal (`AnalyticsSidebar.vue:102`).
- **Failure scenario**: A room device goes offline/read fails; the shadow keeps the last values with `quality: 'stale'` (e.g. `run=true`, `fault=false`). DevicePanel still shows "运行 1" for that unit/group/summary as if fresh, with no red/bad styling; only expanding to the per-unit detail shows red cell text. An operator scanning the right sidebar sees a normal running count for a stale device.
- **Suggested fix**: Track quality in `groupPoints` (e.g. count `staleUnits`/`unknownUnits`, or compute `runningKnown` only from `quality === 'good'`), and mark the summary/group stat as bad or show `运行 1（1 台陈旧）` when any `run`/`fault` member's quality is not `good`; at least apply an `is-bad` style when there are non-good members, matching the heatmap's "不假装全部正常" rule.
- **Tests**: Add a `grouping`/`devicePanel` test where a unit's `run`/`fault` point has `quality: 'stale'`; assert the summary/group exposes the stale condition (or excludes the stale unit from known counts) and applies bad styling.

---

### [LOW] `auditTimer` is leaked if the composable is stopped while `start()` is still awaiting initial requests
- **File**: frontend/src/composables/useSwitchboard.ts:624-644 (line 642), 646-661
- **Category**: concurrency
- **Confidence**: high
- **Evidence**: `start()` awaits several API calls, then unconditionally creates the audit interval after them:
  ```ts
  // useSwitchboard.ts:637-643
  } catch (error) {
    ...
  }
  startPolling()
  auditTimer = window.setInterval(refreshAudit, 4000)
  void connectEvents()
  ```
  `startPolling()` guards `if (!running) return`, and `connectEvents()` guards `if (!running || eventController) return`, but the `auditTimer` assignment has no `running` check. `stop()` (called from `App.vue` `onBeforeUnmount` and in tests) sets `running = false` and clears `auditTimer` only if it was already assigned (`useSwitchboard.ts:659`).
- **Failure scenario**: App unmounts (or `stop()` is called) while the initial `/api/models` / `/api/state` request is still pending (slow server or 20s timeout; tests with deferred promises). When the awaited call settles, `start()` resumes, `startPolling()` returns early, but `auditTimer` is created and never cleared; `refreshAudit()` then runs every 4s forever against a detached component (and in dev HMR/tests leaks timers and requests).
- **Suggested fix**: Check `if (!running) return` immediately after the `try/catch` block (before `startPolling()`, `auditTimer`, and `connectEvents()`), or guard the interval creation and clear it when `running` is false. Also cancel in-flight initial requests using an AbortController owned by `stop()`.
- **Tests**: Add a `switchboard.test.ts` test with fake timers: make `/api/models` return a deferred promise, call `const p = board.start()`, call `board.stop()`, resolve the promise, await `p`, then advance 8s and assert no `/api/audit` requests are issued after `stop()`.
