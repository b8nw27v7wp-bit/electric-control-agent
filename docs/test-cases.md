# switchboard 测试用例（v1 离线范围）

| 项目 | 内容 |
|---|---|
| 文档版本 | 1.0（2026-12-16；2026-12-17 补测口径见 §1.2） |
| 代码基线 | `main` @ `d3bd7bb` + 2026-12-17 修复（工作区未提交） |
| 适用范围 | 离线可验证部分：设备档案、策略、网关、状态、审计、技能、Agent、HTTP/Web、调度、历史、工具脚本、安全边界 |
| 不适用范围 | 真机 Modbus TCP/RTU、8h 浸泡、物理急停按钮、现场验收签字（见 §5，状态 = 待现场） |
| 维护规则 | 新增或变更用例时同步本表；没有实际执行证据的项不得写成「通过」 |

## 1. 测试环境与执行入口

| 项 | 值 |
|---|---|
| 操作系统 | Windows 11（Git Bash / MSYS 终端） |
| Python | 项目虚拟环境 `.venv/Scripts/python`（3.12） |
| 测试框架 | pytest 8 + pytest-asyncio；`tests/` 默认 Mock 传输层、内存 SQLite / 临时目录，不连真实硬件、不联网、不写仓库目录 |
| 前端 | Vue 3 + TypeScript + Vitest（`frontend/`，当前 20 个测试文件 / 138 项，2026-12-17 定时任务面板口径） |
| 一键质量门 | `.venv/Scripts/python scripts/check.py --full`（pytest → ruff → mypy → qa 语料 → selftest → 前端测试 → 前端同步检查） |
| 安全扫描 | `uvx bandit -r src/switchboard`、`uvx pip-audit -r <uv export 依赖清单>`、`pytest tests/test_security.py` |

### 1.1 本次执行结果（2026-12-16）

| 检查 | 命令 | 结果 |
|---|---|---|
| 自动化测试 | `.venv/Scripts/python -m pytest -q` | **622 passed, 1 skipped**（共收集 623 项；跳过项为 Windows 无符号链接权限的归档用例 `test_review_high_archive.py::test_archive_skips_symlinks_even_in_audit_and_dist`） |
| 静态检查 | `.venv/Scripts/python -m ruff check src tests scripts` | All checks passed |
| 类型检查 | `.venv/Scripts/python -m mypy src/switchboard` | Success: no issues found |
| 自检 | `.venv/Scripts/switchboard selftest` | 9/9 通过（可重复执行，见 TC-SEC-21） |
| 前端测试 | `cd frontend && npm test` | 15 files / 84 passed |
| 静态安全扫描 | `uvx bandit -r src/switchboard` | 0 个未处置告警（误报已逐条复核并标注，见 `docs/security-testing.md`） |
| 依赖漏洞扫描 | `uvx pip-audit -r <运行时依赖清单>` | No known vulnerabilities found |

### 1.2 2026-12-17 复测口径

| 检查 | 命令 | 结果 |
|---|---|---|
| 自动化测试 | `.venv/Scripts/python -m pytest -q` | **879 passed, 1 skipped**（共收集 880 项，65 个测试文件；跳过项同上；新增 `tests/test_fix_2026_12_17.py` 与 `tests/test_low_fix_*.py` 回归） |
| 静态检查 | `.venv/Scripts/python -m ruff check src tests scripts` | All checks passed |
| 类型检查 | `.venv/Scripts/python -m mypy src/switchboard` | Success: no issues found（56 files） |
| 前端测试 | `cd frontend && npm test` | 18 files / 106 passed |
| 前端构建 | `cd frontend && npm run build` | vue-tsc + vite build 通过 |

### 1.3 2026-12-17 功能补充用例

| 检查 | 命令 | 结果 |
|---|---|---|
| 功能补充用例 | `.venv/Scripts/python -m pytest -q tests/test_functional_*.py` | **110 passed**（7 个新文件） |
| 天气自动规划与展示 | `.venv/Scripts/python -m pytest -q tests/test_weather_auto_plan.py` | **31 passed**（配置校验、规划器幂等/取消、HTTP/CLI/Skill、启动自动规划） |
| 全量自动化测试 | `.venv/Scripts/python -m pytest -q` | **1027 passed, 1 skipped**（共收集 1028 项） |
| 静态检查 | `.venv/Scripts/python -m ruff check src tests scripts` | All checks passed |
| 类型检查 | `.venv/Scripts/python -m mypy src/switchboard` | Success: no issues found（57 source files） |
| 前端测试 | `cd frontend && npm test` | 19 files / 116 passed（新增 `weather.test.ts` 10 项） |
| 前端构建 | `cd frontend && npm run build` | vue-tsc + vite build 通过 |

### 1.4 2026-12-17 定时任务 Web 面板补充

| 检查 | 命令 | 结果 |
|---|---|---|
| 前端测试 | `cd frontend && npm test` | **20 files / 138 passed**（新增 `schedules.test.ts` 21 项：展示辅助、`useSchedules` 轮询/操作/执行记录、`SchedulePanel` 交互） |
| 前端构建 | `cd frontend && npm run build` | vue-tsc + vite build 通过（产物同步检查通过） |
| 后端回归（调度/天气/安全） | `.venv/Scripts/python -m pytest -q tests/test_schedules.py tests/test_weather_auto_plan.py tests/test_security.py` | **127 passed** |
| 全量质量门 | `.venv/Scripts/python scripts/check.py` | **1035 passed, 1 skipped**；ruff / mypy / qa-corpus / 前端测试 / 前端同步检查全部 PASS |

## 2. 用例编号规则与分层

- 编号：`TC-<模块>-<序号>`；现场未覆盖项：`TC-FIELD-<序号>`；安全项在 `docs/security-testing.md` 用 `SEC-<序号>` 单独编号并映射到 `tests/test_security.py`。
- 分层：单元（模型/策略/编码）→ 集成（Runtime + Mock 传输 + Skill/Gateway）→ 协议模拟（进程内 pymodbus TCP 从站 / 假串口 client）→ 接口层（ASGI TestClient）→ 安全（攻击面用例）。
- 每条用例对应已有自动化测试；「结果」列均为 2026-12-16 实际执行结果，未单独跑过的手工步骤不写「通过」。

## 3. 功能测试用例

### 3.1 设备档案与编解码（TC-DEV）

| 编号 | 用例名称 | 前置条件与步骤 | 预期结果 | 自动化对应 | 结果 |
|---|---|---|---|---|---|
| TC-DEV-01 | 时长单位解析 | 解析 `500ms` / `2s` / `1.5m` / `1h` 等写法；再输入非法串 | 合法值换算为秒；非法串抛 `ProfileError` | `test_profile.py::test_parse_duration_units`、`test_parse_duration_rejects_garbage` | 通过 |
| TC-DEV-02 | 缩放整型往返 | uint16 点 scale=0.1、offset=0，写入 23.5 后回读 | 编码字为 235，解码回 23.5 | `test_profile.py::test_scaled_uint16_roundtrip` | 通过 |
| TC-DEV-03 | int16 负数往返 | int16 点写入 -123 再解码 | 保持符号与数值 | `test_profile.py::test_int16_negative_roundtrip` | 通过 |
| TC-DEV-04 | float32 往返 | float32 保持寄存器写入 1.5 / -0.25 | 解码误差在 float32 表示范围内 | `test_profile.py::test_float32_roundtrip` | 通过 |
| TC-DEV-05 | 点类型与 dtype 一致性 | bool 点声明为 holding_register；寄存器点声明 dtype=bool | 装载期拒绝 | `test_profile.py::test_bit_point_rejects_register_dtype`、`test_register_point_rejects_bool_dtype` | 通过 |
| TC-DEV-06 | 只读区不可写 | input_register / discrete_input 点标 `writable: true` | 装载期拒绝 | `test_profile.py::test_readonly_kind_cannot_be_marked_writable` | 通过 |
| TC-DEV-07 | 越界编码拒绝 | 对量程 0–100 的点编码 101 / -1；对整型宽度外的值编码 | 抛出编码错误，不产生线上字 | `test_profile.py::test_encode_rejects_out_of_range`、`test_review_fixes.py::test_integer_encode_rejects_out_of_width_values` | 通过 |
| TC-DEV-08 | 非法边界装载期拒绝 | 档案声明 NaN/Inf 边界、无法表示的边界、非有限 emergency_value | 装载期 `ProfileError`，不进入运行 | `test_profile.py::test_profile_load_rejects_unrepresentable_bounds`、`test_review_high_core.py::test_profile_rejects_nan_and_unrepresentable_emergency_value` | 通过 |
| TC-DEV-09 | 地址重叠拒绝 | 两个点映射到同一寄存器地址 | 装载期拒绝 | `test_profile.py::test_overlapping_points_rejected` | 通过 |
| TC-DEV-10 | min_interval 下限 | `min_interval_s` 小于实现下限 / 非正 | 被钳制到下限或在装载期拒绝 | `test_profile.py::test_min_interval_floor_enforced` | 通过 |
| TC-DEV-11 | 未知点提示 | 访问/查询不存在的点名 | 报错列出可用点名或备选 | `test_profile.py::test_unknown_point_lists_alternatives`、`test_resolver.py::test_unknown_signal_lists_available_names` | 通过 |
| TC-DEV-12 | 字序默认与影响范围 | 不写 `word_order` 时读 float32；分别设置 big / little 读 int32/uint32/float32；读 16 位点 | 默认 big；little 仅交换 32 位点的字序；16 位点不受影响 | `test_word_order.py`（7 项） | 通过 |
| TC-DEV-13 | 非有限值拒绝 | 写入 NaN / Inf / -Inf | 编码前拒绝，总线无写入 | `test_review_fixes.py::test_nonfinite_values_are_rejected_before_encoding` | 通过 |
| TC-DEV-14 | 字序探针 | 对 big / little 档案与已知期望值运行 `word_order_probe.py`；对 16 位点或缺少 `--expect` | 判定 big / little / 无法判定；16 位点拒绝；未给期望打印两种解码 | `test_word_order_probe.py`（6 项） | 通过 |
| TC-DEV-15 | 档案校验字段拼写 | 提交拼错的策略/请求字段（如 `wordOrder`） | 校验拒绝，不静默忽略 | `test_review_fixes.py::test_security_fields_are_forbidden_when_misspelled` | 通过 |

### 3.2 策略引擎（TC-POL）

| 编号 | 用例名称 | 前置条件与步骤 | 预期结果 | 自动化对应 | 结果 |
|---|---|---|---|---|---|
| TC-POL-01 | range 越界拒绝且零总线写入 | 配置 0–100 的 range 规则，写入 150 | 判定 DENY，无传输层写调用 | `test_policy_rules.py::test_range_rule_denies_out_of_bounds_without_bus_write` | 通过 |
| TC-POL-02 | range 区间交集放行 | 多条 range 规则取交集内的值 | 判定 ALLOW | `test_policy_rules.py::test_range_rule_allows_value_inside_intersection` | 通过 |
| TC-POL-03 | interlock 条件满足拒绝 | 条件点读数为触发值，执行被联锁点写入 | 判定 DENY，规则 ID 可见 | `test_policy_rules.py::test_interlock_denies_when_condition_met` | 通过 |
| TC-POL-04 | interlock 条件不满足放行、不误伤未列点 | 条件点未触发；写入非该互锁规则涉及的点 | 放行；规则不误拦未列出的点 | `test_policy_rules.py::test_interlock_allows_when_condition_not_met`、`test_interlock_does_not_over_block_unlisted_point` | 通过 |
| TC-POL-05 | interlock 状态未知 fail-closed | 条件点读数为 error/unknown/NaN | 拒绝写入并给出原因 | `test_policy_rules.py`、`test_review_fixes.py::test_nan_reading_is_error_and_interlock_fails_closed`、`test_state.py::test_interlock_still_denies_after_poller_read_failure` | 通过 |
| TC-POL-06 | 确认规则阈值 | HIGH 风险且匹配需确认规则 → 待确认；LOW 风险或低于阈值 → 直接判定 ALLOW | 仅命中时返回 CONFIRM 与 token | `test_policy_rules.py::test_require_confirm_rule_triggers_above_its_threshold`、`test_require_confirm_rule_does_not_trigger_for_low_risk` | 通过 |
| TC-POL-07 | min_interval 规则 | 规则定义间隔内重复写；间隔过后再写 | 窗口内 DENY；窗口外 ALLOW | `test_policy_rules.py::test_min_interval_rule_denies_inside_policy_interval`、`test_min_interval_rule_allows_after_interval_elapsed` | 通过 |
| TC-POL-08 | 装载期引用校验 | 策略引用不存在的设备/点、或互锁条件点拼写错误 | 装载失败并指出规则与点位 | `test_review_fixes.py::test_policy_references_are_validated_at_load`、`test_interlock_when_point_typo_is_rejected` | 通过 |
| TC-POL-09 | 策略值域校验 | 策略阈值写 NaN/Inf、保留值；对 bool 点写 range 规则 | 装载期拒绝 | `test_review_high_core.py::test_policy_rejects_nonfinite_and_reserved_values`、`test_policy_rejects_range_rule_on_bit_point` | 通过 |
| TC-POL-10 | 策略热更新成功 | 修改 `policy.yaml` 增加/调整规则后调用 `reload_policy*` 与 `POST /api/policy/reload` | 同一 engine 立即按新规则判定；返回规则摘要 | `test_policy_reload.py::test_reload_applies_new_range_rule_immediately`、`test_reload_policy_async_picks_up_new_rule` | 通过 |
| TC-POL-11 | 坏配置热更新保留旧策略 | 依次写入坏 YAML、引用不存在点、删除 policy 文件、空规则、非 UTF-8 | 抛出 `PolicyConfigError` / HTTP 400；旧规则仍按原样判定 | `test_policy_reload.py` 其余 5 项、`test_server.py::test_policy_reload_rejects_bad_config` | 通过 |
| TC-POL-12 | 热更新审计事件 | 成功/失败重载后查询审计 API 与 JSONL | 产生 `kind=event` 的 `policy_reload` / `policy_reload_failed` 记录，含规则数/错误文本 | `test_audit_events.py`（5 项） | 通过 |
| TC-POL-13 | 策略离线自检 CLI | `switchboard policy check` 对合法配置、引用不存在点、坏 YAML | 合法退出 0；非法退出 2 并打印具体问题 | `test_cli_policy.py`（3 项） | 通过 |
| TC-POL-14 | 互锁条件点集合计算 | 无规则、仅非 interlock 规则、多条互锁规则 | 返回空集合 / 去重后的精确条件点列表 | `test_policy_watch_points.py`（3 项） | 通过 |
| TC-POL-15 | 互锁表达式运算分支 | and/or/比较/取反等条件分支 | 结果符合布尔语义 | `test_review_fixes.py::test_interlock_operator_branches` | 通过 |

### 3.3 写入网关：回读、确认、急停（TC-GW）

| 编号 | 用例名称 | 前置条件与步骤 | 预期结果 | 自动化对应 | 结果 |
|---|---|---|---|---|---|
| TC-GW-01 | 正常写入 | 合法设备/点/值，低风险 | 写后回读一致 → `applied`、`verified=true`、审计有记录 | `test_gateway.py::test_write_applies_and_verifies` | 通过 |
| TC-GW-02 | 回读不一致 | 模拟写成功但回读值未变；或回读抛错 | 分别得到 `verify_mismatch` / `unverified`，不得标 `applied` | `test_gateway.py::test_verify_mismatch_detected`、`test_review_fixes.py::test_no_verify_marks_unverified_and_keeps_shadow_clean`、`test_p2_fixes.py::test_write_keeps_readback_quality` | 通过 |
| TC-GW-03 | 非独占写入告警 | 档案 `exclusive_write: false`，回读不一致 | 回执带 `warning`、审计带 `warning`，不误判为故障 | `test_gateway.py::test_non_exclusive_mismatch_is_warning_not_fault`、`test_audit.py::test_non_exclusive_warning_reaches_jsonl` | 通过 |
| TC-GW-04 | min_interval 拒绝 | 同一设备点两次写入间隔小于 `min_interval_s` | 第二次被拒（规则 `min_interval`），总线上无第二次写 | `test_gateway.py::test_min_interval_rejects_second_write` | 通过 |
| TC-GW-05 | 网关层静态拒绝 | 写入只读点、未知点、类型不符（bool 点写字符串/数字） | `rejected`，不触达传输层 | `test_gateway.py::test_static_denies_readonly_unknown_and_wrong_type` | 通过 |
| TC-GW-06 | 量程拒绝不触总线 | 值超出档案边界 | 策略层拒绝，mock 写入计数为 0 | `test_gateway.py::test_range_rejected_before_any_bus_traffic` | 通过 |
| TC-GW-07 | 未知设备/点返回回执 | 直接调 gateway 写不存在的设备或点 | 返回 `rejected` 回执（不抛未捕获异常） | `test_review_fixes.py::test_unknown_device_and_point_return_rejected_receipts` | 通过 |
| TC-GW-08 | NaN/Inf 读数的状态语义 | 设备返回非有限值 | 读数质量记为 `error`；互锁 fail-closed；HTTP 序列化为 null 不 500 | `test_review_fixes.py::test_nan_reading_is_error_and_interlock_fails_closed`、`test_state_endpoint_serializes_nan_without_500` | 通过 |
| TC-GW-09 | float32 回读容差 | 写入 1.5 等 float32 值 | 回读按相对容差判定一致 | `test_review_fixes.py::test_float32_readback_uses_relative_tolerance` | 通过 |
| TC-GW-10 | 急停覆盖与安全值 | 触发 `emergency_stop()` | 跳过互锁/设备状态但保留量程与静态检查；覆盖全部可写输出；开关置 false、模拟量写安全值（默认 min/0），`emergency_stop: false` 的点跳过 | `test_gateway.py::test_emergency_stop_ignores_min_interval`、`test_emergency_stop_skips_readonly_points`、`test_p2_fixes.py::test_emergency_stop_zeroes_writable_analog_outputs`、`test_emergency_value_override_and_opt_out`、`test_emergency_value_must_stay_in_range`、`test_hospital_scenario.py::test_estop_covers_room_outputs_and_zeroes_valves` | 通过 |
| TC-GW-11 | 急停闩锁与复位 | 急停后尝试普通写入；`reset_estop()` 后再写 | 闩锁期间一律 `rejected/estop_latch`；复位后恢复 | `test_review_fixes.py::test_estop_aborts_inflight_batch_and_latches`、`test_review_high_core.py::test_shared_estop_state_survives_new_instance` | 通过 |
| TC-GW-12 | 急停不等待普通锁、隔离坏点 | 普通写持有锁时触发急停；某点写抛错 | 急停不被普通写锁阻塞；坏点不影响其余点继续下发 | `test_review_high_core.py::test_emergency_stop_does_not_wait_for_normal_write_lock`、`test_emergency_stop_isolates_bad_point` | 通过 |
| TC-GW-13 | 确认 token 绑定与单次性 | 签发 token 后修改命令字段重放；同一 token 二次确认 | 字段不匹配被拒；成功后重放返回 `rejected` | `test_gateway.py::test_confirm_token_roundtrip`、`test_fault_drills.py::test_confirm_token_replay_is_rejected`、`test_review_fixes.py::test_verify_token_survives_non_ascii_signature` | 通过 |
| TC-GW-14 | 确认复核使用当前策略 | 签发 token 后热更新添加确认规则/提高风险/改变互锁或量程状态，再 `confirm()` | 非 ALLOW 一律拒绝（含新增确认规则），不跳过新规则 | `test_gateway_preview.py::test_confirm_succeeds_while_its_issuing_rule_still_exists`、`test_confirm_cannot_bypass_a_newly_added_confirm_rule`、`test_review_high_core.py::test_confirm_recheck_uses_original_high_risk_for_new_rule`、`test_confirm_low_risk_token_still_allows_original_low_rule` | 通过 |
| TC-GW-15 | 急停作废旧确认与在途确认 | 急停前签发 token / 急停与复位发生在确认复核期间 | 旧 token 与并发确认一律中止，无写入 | `test_review_high_core.py::test_token_issued_before_estop_stays_invalid_after_ttl_reload`、`test_confirm_aborts_when_estop_and_reset_happen_during_refresh`、`test_review_fixes.py::test_estop_invalidates_pending_confirmation`、`test_review_medium_server_skills.py::test_estop_clears_pending_even_when_gateway_raises` | 通过 |
| TC-GW-16 | 跨进程确认签名 | 设置 / 不设置 `SWITCHBOARD_CONFIRM_SECRET` 启动两个进程签验 token | 有共享密钥可互验；无共享密钥互不通过 | `test_p2_fixes.py::test_confirm_secret_is_shared_across_processes`、`test_confirm_tokens_do_not_cross_processes_without_secret` | 通过 |
| TC-GW-17 | 写前预演 `preview` / `set --dry-run` | 预演 allow / deny / confirm 三种命令 | 返回决策；不写硬件、不写审计、不改影子状态；预览 token 不可执行；闩锁下 deny | `test_gateway_preview.py`（6 项）、`test_cli_dry_run.py`（4 项） | 通过 |
| TC-GW-18 | 重复点与批量上限 | 同一批命令写同一设备点两次；场景批量超过上限 | 重复点 `rejected/duplicate_point`；超限整批不执行 | `test_review_fixes.py`、`test_scene.py::test_batch_over_limit_executes_nothing` | 通过 |
| TC-GW-19 | 权限标志不可由调用方伪造 | 在 `DeviceCommand` 中塞入急停授权字段 | 字段不允许或校验拒绝，急停权威只来自 `emergency_stop()` | `test_review_fixes.py::test_device_command_cannot_carry_emergency_authority` | 通过 |

### 3.4 影子状态、轮询与推送（TC-STATE）

| 编号 | 用例名称 | 前置条件与步骤 | 预期结果 | 自动化对应 | 结果 |
|---|---|---|---|---|---|
| TC-STATE-01 | 陈旧判定 | 超过 `stale_after_s` 后读取 `aged()` | 质量降为 `stale`；未超时保持 `good` | `test_state.py::test_aged_marks_stale_past_threshold`、`test_aged_keeps_fresh_reading_good` | 通过 |
| TC-STATE-02 | 错误不降级为 stale | 读数为 error 且超时 | 仍报 error，不伪装成 stale | `test_state.py::test_aged_never_downgrades_error_to_stale` | 通过 |
| TC-STATE-03 | 单调时钟防回拨 | 调整墙钟后判断陈旧；无单调时钟时回退墙钟；读失败保留上次 `read_at` | 判定按单调时钟；异常时合理回退；失败不清空最后时间戳 | `test_review_fixes.py::test_staleness_uses_monotonic_clock_not_wall_clock`、`test_readings_without_monotonic_clock_fall_back_to_wall_clock`、`test_read_failure_preserves_last_read_timestamp` | 通过 |
| TC-STATE-04 | 状态容量与清理 | 超出容量写入；`forget(device)` | 淘汰最旧键；只清目标设备 | `test_state.py::test_capacity_evicts_oldest_key`、`test_forget_clears_one_device_only` | 通过 |
| TC-STATE-05 | Poller 生命周期与容错 | 启动/停止/暂停；设备读失败 | 启停幂等；暂停不发 tick；单设备失败不影响其它设备且按设备退避 | `test_state.py::test_poller_refreshes_points_and_stops_cleanly`、`test_poller_stop_and_start_are_idempotent`、`test_poller_pause_suspends_ticks`、`test_poller_survives_read_failures`、`test_p2_fixes.py::test_poller_backs_off_failing_device`、`test_review_fixes.py::test_poller_backs_off_bad_point_not_whole_device` | 通过 |
| TC-STATE-06 | pull 模式互锁点刷新 | pull 模式下互锁条件点已陈旧，执行写入 | 写前刷新互锁条件点再判定 | `test_review_fixes.py::test_pull_mode_refreshes_stale_interlock_points` | 通过 |
| TC-STATE-07 | 变更监听器 | 值/质量变化、NaN 读数、监听器抛异常 | 只在值或质量变化时通知；NaN 不刷屏；监听器异常不打断状态更新 | `test_state_stream.py::test_listener_fires_on_first_value_and_changes_only`、`test_nan_readings_do_not_spam_change_events`、`test_listener_exception_does_not_break_other_listeners_or_state` | 通过 |
| TC-STATE-08 | SSE 广播与慢订阅者 | 多订阅者、慢订阅者、关闭 `close()` | 快订阅者收到变更与心跳；慢订阅者丢最旧事件；close 唤醒等待中的流；订阅以调用时刻注册 | `test_state_stream.py::test_broadcaster_delivers_changes_and_heartbeats`、`test_broadcaster_drops_oldest_for_slow_subscriber`、`test_stream_registers_on_call_not_on_first_iteration`、`test_close_wakes_a_waiting_stream` | 通过 |
| TC-STATE-09 | SSE 端点与鉴权 | 建立 `GET /api/events`；配置 token 后无头请求 | 先发 snapshot/state 事件；无 token 返回 401 | `test_server_events.py::test_events_streams_hello_and_snapshot`、`test_events_requires_token_when_configured` | 通过 |

### 3.5 审计（TC-AUDIT）

| 编号 | 用例名称 | 前置条件与步骤 | 预期结果 | 自动化对应 | 结果 |
|---|---|---|---|---|---|
| TC-AUDIT-01 | 审计要素完整 | 执行一次写入后读取审计记录 | 记录包含操作者、设备、点、请求值、判定、回执、时间戳 | `test_audit.py::test_record_answers_who_what_and_why` | 通过 |
| TC-AUDIT-02 | JSONL 落盘与重启追加 | 写多条记录；重启 `JsonlSink` 继续写；`stop()` | 每行一条可解析 JSON；重启后追加不覆盖；stop 前队列刷完 | `test_audit.py::test_jsonl_record_is_single_line_and_parsable`、`test_jsonl_sink_appends_across_restarts`、`test_sink_flushes_queue_on_stop` | 通过 |
| TC-AUDIT-03 | 轮转与保留份数 | 达到轮转阈值；文件数超过 `keep` | 旧文件保留为分片并新建活动文件；最多保留 `keep` 份；分片不被误删 | `test_audit.py::test_rotation_keeps_old_file_and_starts_new_one`、`test_prune_keeps_at_most_n_files`、`test_review_medium_core.py`、`test_review_fixes.py::test_rotation_fallback_keeps_records_readable` | 通过 |
| TC-AUDIT-04 | 落盘失败降级 | 审计路径不可写时写入设备点 | 硬件仍写入成功，回执 `audit_ok=false`，`degraded=true` | `test_audit.py::test_unwritable_path_degrades_but_write_still_applies`、`test_fault_drills.py::test_audit_unwritable_marks_receipt_but_hardware_still_applies` | 通过 |
| TC-AUDIT-05 | 落盘恢复 | 目录恢复可写后继续写入 | 自动重试成功并清除 `degraded`；缓冲不丢不重 | `test_p2_fixes.py::test_jsonl_sink_recovers_after_disk_becomes_writable`、`test_review_high_audit.py`（3 项） | 通过 |
| TC-AUDIT-06 | 审计事件（策略重载/急停复位/任务批准） | 触发对应操作后读取审计 | 生成 `kind=event`、`status=event` 记录；旧 command 行仍可解析 | `test_audit_events.py`（5 项）、`test_review_medium_server_skills.py::test_resume_records_audit_event` | 通过 |
| TC-AUDIT-07 | 审计查询与导出 CLI | `audit --file/--file --tail/--since/--json/--export`；缺失文件、非法 `--since`、负数 `--tail` | 输出筛选结果；缺失文件退出 1；非法参数退出 2；导出与当前文件逐条一致 | `test_audit_cli.py`（16 项）、`test_p2_drills.py::test_audit_export_matches_current_file` | 通过 |
| TC-AUDIT-08 | 非有限值清洗与坏行容错 | 事件数据含 NaN/Inf；JSONL 混入截断 UTF-8 行 | 写出前清洗为 null；读取跳过坏行并告警 | `test_review_medium_core.py::test_audit_record_sanitizes_non_finite_event_data`、`test_review_fixes.py::test_read_jsonl_survives_truncated_utf8` | 通过 |
| TC-AUDIT-09 | 交付归档 | 运行 `archive_release.py` 生成 zip | 含 SHA256 manifest、配置、文档、证据；排除 `*.local.yaml` 与符号链接 | `test_p3_delivery.py`、`test_review_high_archive.py`（2 项通过、1 项因环境跳过） | 通过/跳过 |

### 3.6 技能、场景与信号解析（TC-SKILL）

| 编号 | 用例名称 | 前置条件与步骤 | 预期结果 | 自动化对应 | 结果 |
|---|---|---|---|---|---|
| TC-SKILL-01 | 信号名/别名解析 | 通过信号别名解析到设备与点；请求未知信号 | 正确映射（含只读标注）；未知信号列出可用名 | `test_resolver.py::test_resolves_by_name_and_alias`、`test_unknown_signal_lists_available_names`、`test_catalog_marks_readonly_signals` | 通过 |
| TC-SKILL-02 | 信号表装载期校验 | 绑定不存在的点/设备；定义重复别名；名称与 key 不一致 | 装载期失败并报错 | `test_resolver.py::test_binding_to_missing_point_fails_at_load`、`test_binding_to_missing_device_fails_at_load`、`test_duplicate_alias_rejected`、`test_review_medium_core.py::test_signal_config_rejects_name_key_mismatch` | 通过 |
| TC-SKILL-03 | 场景展开为有序命令 | 执行场景 `outpatient_day` | 按声明顺序展开全部步骤，经 Skill → Gateway 执行并回读 | `test_scene.py::test_scene_expands_to_ordered_commands`、`test_server.py::test_scene_endpoint_runs_deterministically`、`test_hospital_scenario.py::test_scene_outpatient_day_applies_in_one_batch` | 通过 |
| TC-SKILL-04 | 场景异常路径 | 未知场景；步骤类型/百分数不合法；部分步骤失败；回读不一致 | 未知场景列备选；非法步骤装载期/执行前拒绝；部分失败如实上报；verify_mismatch 使场景 `ok=false` | `test_scene.py::test_scene_unknown_name_lists_alternatives`、`test_scene_rejects_wrong_step_kind`、`test_partial_failure_is_reported_not_hidden`、`test_verify_mismatch_makes_scene_not_ok` | 通过 |
| TC-SKILL-05 | 逐台用电设备模型与策略 | 机房信号解析；直接写设备启停需确认；功率机房/配电室逐台控制 | 每台用电设备可单独启停；启停命中确认规则；阀门/设定点受量程限制 | `test_hospital_scenario.py`（全部 9 项） | 通过 |
| TC-SKILL-06 | 读表与设定点校验 | `read_meter` 读命名信号/未知信号/降级质量；`set_level` 非百分数或缺失量程；`set_temperature` 非温度可写点 | 正确读数；错误参数被拒；质量降级如实标注 | `test_p2_fixes.py::test_read_meter_reads_named_signals`、`test_read_meter_rejects_unknown_signal`、`test_read_meter_marks_degraded_quality`、`test_review_medium_server_skills.py::test_set_level_rejects_non_percent_and_missing_range`、`test_weather.py::test_set_temperature_skill_only_accepts_writable_temperature_setpoints` | 通过 |
| TC-SKILL-07 | Skill 不接触地址 | 系统提示词与列表设备输出 | 只出现信号名/场景名，不出现设备寄存器地址 | `test_agent.py::test_system_prompt_lists_signals_not_addresses`、`test_p2_fixes.py::test_list_devices_includes_signals_and_scenes` | 通过 |
| TC-SKILL-08 | 急停技能走网关 | 执行 `emergency_stop` 技能 | 与 `gateway.emergency_stop()` 完全一致并记审计 | `test_p2_fixes.py::test_emergency_skill_runs_through_gateway`、`test_gateway.py::test_emergency_skill_not_exposed` | 通过 |

### 3.7 Agent 与模型交互（TC-AGENT）

| 编号 | 用例名称 | 前置条件与步骤 | 预期结果 | 自动化对应 | 结果 |
|---|---|---|---|---|---|
| TC-AGENT-01 | 工具调用闭环 | 模型先返回工具调用，再生成最终答复 | 工具结果回灌后输出最终文本；系统提示/历史结构合法 | `test_agent.py::test_tool_then_final_answer`、`test_plain_text_turn_returns_immediately` | 通过 |
| TC-AGENT-02 | 异常工具调用 | 未知工具名；参数非法；业务失败 | 以 `is_error` 结果回灌模型，不崩溃、不重试 | `test_agent.py::test_unknown_tool_is_fed_back_as_error`、`test_invalid_arguments_are_fed_back_as_error`、`test_business_failure_is_an_error_result` | 通过 |
| TC-AGENT-03 | 策略拒绝对模型可见 | 写入被策略拒绝 | 拒绝原因（规则/理由）进入工具结果供模型解释 | `test_agent.py::test_policy_rejection_is_visible_to_model` | 通过 |
| TC-AGENT-04 | 并行工具调用 | 一轮多个工具调用 | 结果按顺序合并到一条消息 | `test_agent.py::test_parallel_calls_share_one_result_message_in_order` | 通过 |
| TC-AGENT-05 | 循环保护 | 模型持续调用工具 | 达到最大步数后停止并给出结果 | `test_agent.py::test_max_steps_stops_a_looping_model` | 通过 |
| TC-AGENT-06 | 确认 token 不泄露给模型 | 触发需确认操作 | tool_result 中不含确认 token；新轮清空上一轮 pending | `test_agent.py::test_confirm_pending_token_never_reaches_the_model`、`test_new_turn_clears_previous_pending` | 通过 |
| TC-AGENT-07 | 上下文修复 | 模型异常、取消、上下文溢出、恢复后继续 | 历史保持合法成对结构，不重放已执行工具 | `test_review_medium_agent.py`（7 项）、`test_review_high_llm_history.py`（9 项）、`test_review_fixes.py::test_trim_history_keeps_tool_pairing`、`test_context_overflow_does_not_replay_executed_tools` | 通过 |
| TC-AGENT-08 | 会话关闭释放客户端 | `AgentSession.aclose()` / 会话淘汰 | 调用 LLM `aclose()`，连接不泄漏 | `test_p2_fixes.py::test_agent_session_aclose_closes_llm`、`test_server.py::test_sessions_are_capped` | 通过 |

### 3.8 HTTP / Web 接口（TC-HTTP）

| 编号 | 用例名称 | 前置条件与步骤 | 预期结果 | 自动化对应 | 结果 |
|---|---|---|---|---|---|
| TC-HTTP-01 | 基础端点 | `GET /api/health`、`/api/state`、`/api/devices`、`/`、静态资源 | 200；状态点带 `quality` 与时间戳；点表字段齐全；页面引用资源可取回 | `test_server.py::test_health`、`test_vite_index_and_assets_are_served`、`test_state_lists_devices_with_quality`、`test_devices_lists_profile_and_point_table` | 通过 |
| TC-HTTP-02 | 对话会话 | 两轮 `/api/chat`；切换 provider/model；超上限建会话 | 复用 session_id；切换失败保留原会话；超上限淘汰旧会话 | `test_server.py::test_chat_uses_session_and_provider`、`test_review_medium_server_skills.py::test_switch_to_invalid_provider_keeps_existing_session`、`test_busy_session_is_retired_after_turn` | 通过 |
| TC-HTTP-03 | 确认通道 | `POST /api/confirm` 未知 token；合法 pending token 重放 | 未知 token 404；重放被拒；急停清空 pending | `test_server.py::test_unknown_confirm_token_is_404`、`test_review_fixes.py::test_estop_invalidates_pending_confirmation` | 通过 |
| TC-HTTP-04 | 急停/复位端点 | `POST /api/estop`（无模型）；`POST /api/resume` | 急停不依赖 LLM、返回回执与 `halted=true`；复位清除闩锁并记审计 | `test_server.py::test_estop_works_without_any_model`、`test_same_origin_estop_sets_latch`、`test_review_medium_server_skills.py::test_resume_records_audit_event` | 通过 |
| TC-HTTP-05 | 设置界面 provider 管理 | `GET/PUT/DELETE /api/settings/providers*`、`PUT /api/settings/default`、`POST .../probe` | 只报 `key_set` 与来源、不回显密钥；未知字段 422；探测草稿不落盘；删基线 provider 被拒 | `test_settings.py`（23 项）、`test_server.py::test_models_reports_key_state_without_plaintext` | 通过 |
| TC-HTTP-06 | 调度端点 | 列表、批准、取消、运行记录；急停闩锁下批准；存储缺失 | 状态流转正确；闩锁下 409；取消带确认参数；SQLite 操作在线程中执行 | `test_schedules.py::test_schedules_http_list_approve_cancel_estop_and_runs`、`test_schedules_api_disabled_when_store_missing`、`test_review_medium_server_skills.py::test_cancel_schedule_requires_explicit_confirmation`、`test_schedule_endpoints_use_worker_thread` | 通过 |
| TC-HTTP-07 | 历史与 SQL 控制台 | 会话列表/详情/改名/删除；写 SQL 不带确认、带确认；危险语句；删除活跃会话 | 无 `transcript` 外泄；写需 `confirm_write=true`；危险语句 400；删除后同步移除进程内会话 | `test_history.py::test_history_endpoints_disabled_by_default`、`test_history_rename_and_delete_endpoints`、`test_sql_console_executes_reads_and_gates_writes`、`test_sql_write_is_logged_and_drops_deleted_live_session` | 通过 |
| TC-HTTP-08 | mock 控制端点 | seed/fault/state；非 mock 设备；seed 尊重字序 | 只有 mock 设备可调；数值仅 mock 写入日志增加；little 档案 seed 后回读一致 | `test_server.py::test_mock_fault_injection_roundtrip`、`test_mock_seed_updates_shadow_state`、`test_mock_seed_respects_profile_word_order` | 通过 |

### 3.9 定时任务与天气（TC-SCHED）

| 编号 | 用例名称 | 前置条件与步骤 | 预期结果 | 自动化对应 | 结果 |
|---|---|---|---|---|---|
| TC-SCHED-01 | 调度时间解析 | 5 段 cron、ISO 一次任务、闰年/世纪年、DST 跳变与回拨、非法 cron | 正确计算下次时刻；不存在日期拒绝；DST 不重复执行；非法表达报错 | `test_schedules.py` 前 4 项、`test_review_high_scheduling.py` 前 4 项 | 通过 |
| TC-SCHED-02 | 任务生命周期 | pending → 人工批准 → 到点执行 → 完成/失败/错过 | 未批准不执行；批准后按计划触发一次；过期授权阻止领取；错过记录 `missed` | `test_schedules.py::test_store_lifecycle_pending_approve_cancel`、`test_store_approval_expiry_blocks_claim`、`test_store_missed_run_skips_and_advances`、`test_store_once_missed_is_disabled` | 通过 |
| TC-SCHED-03 | 无人值守授权 | 定时任务命中确认类 Skill；批准后策略变更/量程变化/急停 | 仅跳过签发它的确认规则；策略指纹或急停代次变化即失效，需重新批准 | `test_schedules.py::test_task_grant_skips_confirmation_but_not_range_or_policy_changes`、`test_estop_generation_invalidates_task_grant_even_after_reset`、`test_runner_confirm_task_executes_via_grant_and_blocks_after_policy_change`、`test_review_high_scheduling.py` 后 4 项 | 通过 |
| TC-SCHED-04 | 执行恢复与隔离 | 运行中进程中断后重启；多实例存活；坏 cron/坏时区行 | 中断任务恢复不重复执行；不抢占其它存活实例任务；坏行隔离不影响其它任务 | `test_schedules.py::test_store_claim_and_interrupted_recovery_no_duplicate`、`test_review_medium_scheduling.py::test_recover_does_not_steal_other_live_instance_running_task`、`test_claim_due_tasks_isolates_bad_cron_and_bad_timezone` | 通过 |
| TC-SCHED-05 | Runner 稳定性 | tick 抛异常、任务管线抛错、停止清理任务；急停暂停全部任务 | 异常被隔离；其余任务继续；stop 清理后台任务；急停后任务 await 重新审批 | `test_review_medium_scheduling.py::test_tick_runs_sync_store_io_in_thread_and_does_not_block_loop`、`test_runner_isolates_finish_run_and_audit_errors`、`test_runner_processes_all_claimed_tasks_even_if_one_pipeline_raises`、`test_schedules.py::test_runner_estop_pauses_all_tasks_and_requires_reapproval`、`test_review_low_gaps.py::test_runner_start_runs_loop_and_stop_cleans_up_task` | 通过 |
| TC-SCHED-06 | 天气解析与缓存 | Open-Meteo 响应解析；非有限/非整数天气码；缓存过期与失败回退 | 解析当前/逐日值；非法响应拒绝；缓存期内回退，超期 fail-closed | `test_weather.py` 前 6 项、`test_review_medium_runtime.py::test_parse_open_meteo_rejects_non_finite_or_fractional_code`、`test_parse_open_meteo_accepts_integral_float_code`、`test_open_meteo_fetch_success`、`test_open_meteo_fetch_http_error_and_timeout_normalized` | 通过 |
| TC-SCHED-07 | 天气调温规则 | 阈值/默认值/钳制；死区内不重复写；天气失败不写；受网关量程策略约束 | 仅超出死区时写入目标设定点；失败绝不写设备；量程拒绝生效 | `test_weather.py::test_target_rules_thresholds_default_and_clamp`、`test_apply_weather_setpoint_writes_26_and_skips_within_deadband`、`test_apply_weather_setpoint_does_not_write_on_weather_failure`、`test_apply_weather_setpoint_respects_gateway_range_policy`、`test_schedules.py::test_runner_weather_task_runs_unattended_with_catch_up_and_deadband`、`test_runner_weather_failure_records_failed_without_write` | 通过 |
| TC-SCHED-08 | 配置一致性 | 仓库默认 `weather.yaml` 与信号/策略绑定；天气配置含 NaN | 宁波海曙默认配置无 mock 点；绑定关系可装载；NaN 装载期拒绝 | `test_weather.py::test_shipped_weather_config_is_ningbo_haishu_mock_free`、`test_shipped_config_wires_temperature_setpoint_weather_and_policy`、`test_review_medium_runtime.py::test_mock_weather_nan_rejected_at_load` | 通过 |

### 3.10 历史存储（TC-HIST）

| 编号 | 用例名称 | 前置条件与步骤 | 预期结果 | 自动化对应 | 结果 |
|---|---|---|---|---|---|
| TC-HIST-01 | 会话存取与列表 | 写入一轮对话后读取、列出；超保留数淘汰 | 内容与 transcript 一致；按保留上限淘汰最旧 | `test_history.py::test_chat_store_roundtrip_and_listing`、`test_chat_store_prunes_oldest_sessions` | 通过 |
| TC-HIST-02 | 非法会话 id 拒绝 | 保存/读取 `../evil` 等非法 id | 抛 `HistoryError` 或视为不存在，不越界写文件 | `test_history.py::test_chat_store_rejects_unsafe_session_id`、`test_security.py::test_history_session_id_traversal_is_not_found` | 通过 |
| TC-HIST-03 | 会话持久化恢复 | 服务重启后用原 session_id 继续对话 | 上下文接上，不丢历史 | `test_history.py::test_chat_history_is_persisted_and_restored` | 通过 |
| TC-HIST-04 | 用电采样与聚合 | 采样累加、重载、同毫秒多条、坏行、旧 schema 迁移 | 电量递增正确、重载一致；坏行回退/跳过；迁移成功 | `test_history.py::test_telemetry_accumulates_and_reloads`、`test_review_medium_runtime.py::test_telemetry_same_millisecond_samples_are_both_kept`、`test_totals_bad_row_falls_back_to_zero`、`test_telemetry_record_failure_does_not_advance_memory`、`test_telemetry_prunes_expired_samples_periodically`、`test_old_telemetry_schema_is_migrated` | 通过 |
| TC-HIST-05 | 损坏数据库 | 打开损坏的 history SQLite | 抛 `HistoryError`，不崩服务 | `test_history.py::test_corrupt_database_raises_history_error` | 通过 |
| TC-HIST-06 | SQL 分类与执行 | SELECT/EXPLAIN/只读 PRAGMA/写语句/多语句混合 | 正确分类读/写；写需确认；结果集结构完整 | `test_history.py::test_sql_statement_classification`、`test_sql_console_executes_reads_and_gates_writes` | 通过 |
| TC-HIST-07 | 历史 Skill 降级 | 历史目录未启用时调用查/改历史 Skill | 返回清晰错误，不抛未处理异常 | `test_history.py::test_history_skills_degrade_without_store`、`test_history_skills_query_and_update` | 通过 |

### 3.11 传输层与协议模拟（TC-TRANS）

| 编号 | 用例名称 | 前置条件与步骤 | 预期结果 | 自动化对应 | 结果 |
|---|---|---|---|---|---|
| TC-TRANS-01 | 读取四种数据区 | 对假 pymodbus client 读 coil/discrete/input/holding | 返回 0/1 或 16 位寄存器；按数量截断；高位掩码 | `test_modbus_transport.py::test_read_coils_returns_zero_one_and_passes_unit`、`test_read_bits_are_truncated_to_count`、`test_read_registers_dispatch_all_areas`、`test_read_masks_registers_to_16_bits` | 通过 |
| TC-TRANS-02 | 协议异常处理 | 短响应、异常响应码、连接失败、超时 | 映射为 `ProtocolError` / `Unavailable` 等传输错误 | `test_modbus_transport.py::test_short_register_response_is_protocol_error`、`test_write_error_response_is_protocol_error`、`test_connect_failure_maps_to_unavailable` | 通过 |
| TC-TRANS-03 | pymodbus 版本兼容 | 旧版仅支持 `slave` 参数 | 自动回退 `slave`，调用参数正确 | `test_modbus_transport.py::test_slave_kwarg_for_old_pymodbus` | 通过 |
| TC-TRANS-04 | 写入前置校验 | 向只读区写、数量越界、位值非 0/1 | 校验在访问总线前拒绝 | `test_modbus_transport.py::test_write_rejects_readonly_area_without_bus_traffic`、`test_write_rejects_out_of_range_value`、`test_review_medium_runtime.py::test_bit_region_write_only_accepts_zero_or_one` | 通过 |
| TC-TRANS-05 | 写不重试 | 写超时/写响应异常 | 只发一次写请求，绝不重放 | `test_modbus_transport.py::test_write_never_retries_on_timeout`、`test_p1_rtu_simulation.py::test_rtu_write_timeout_is_not_replayed` | 通过 |
| TC-TRANS-06 | RTU 多从站与重连 | 同串口两 unit_id；读超时后重连 | 正确路由 `unit_id`；重连后其它从站使用新 client | `test_p1_rtu_simulation.py::test_rtu_two_units_share_one_client_and_route_unit_id`、`test_rtu_read_timeout_reconnects_and_sibling_uses_new_client` | 通过 |
| TC-TRANS-07 | 真实 pymodbus TCP 模拟 | 进程内起真实 Modbus TCP 从站，执行只读核对、写入/回读/急停/审计、字序、异常码、离线、多主站告警 | 六类场景全部符合预期（异常码/离线质量 error；多主站仅 warning） | `test_p1_simulation.py`（6 项） | 通过 |
| TC-TRANS-08 | 模拟从站脚本 | 启动 `sim_device.py`，读写点；注入 `--fail-writes`、`--exception-code` | 值/位地址与档案一致；写失败注入只影响目标位；异常码映射 | `test_sim_device.py`（4 项）、`test_review_medium_scripts.py::test_fail_writes_preserves_the_addressed_bit_not_bit_zero` | 通过 |

### 3.12 运维与现场工具（TC-OPS）

| 编号 | 用例名称 | 前置条件与步骤 | 预期结果 | 自动化对应 | 结果 |
|---|---|---|---|---|---|
| TC-OPS-01 | 地址核对工具 `hardware_check.py` | 只读模式；`--expect-raw` 失配；`--expect` 命中；`--write`/`--estop`；`--device` 过滤；little 字序 | 只读不改点；失配非零退出；写/急停经 `CommandGateway` 并回读；过滤生效 | `test_hardware_check.py`（6 项）、`test_review_medium_scripts.py` 前 5 项 | 通过 |
| TC-OPS-02 | 稳定性浸泡 `soak.py` | 短时浸泡并注入周期写 | 无 Task 泄漏；审计轮转正常；非法参数被拒 | `test_p2_drills.py::test_soak_reports_no_task_leak_and_rotates_audit`、`test_review_medium_scripts.py::test_soak_rejects_write_target_without_positive_interval` | 通过 |
| TC-OPS-03 | 离线 TCP 演练 `field_rehearsal.py` | 运行短演练脚本 | 依次完成字序/写入/回读/急停/浸泡并落 JSON 证据；超时能终止模拟器 | `test_field_rehearsal.py`、`test_review_medium_scripts.py::test_field_rehearsal_stop_simulator_kills_on_timeout` | 通过 |
| TC-OPS-04 | 模拟器配置导出 | `sim_device.py --emit-config` 到新目录/已存在目录/危险目录 | 排除 `*.local.yaml` 与密钥；关闭调度器；拒绝危险目标与越界路径 | `test_review_medium_scripts.py::test_emit_config_excludes_local_secrets_and_disables_scheduler`、`test_emit_config_force_rejects_dangerous_and_foreign_dirs`、`test_sim_device.py` | 通过 |
| TC-OPS-05 | 交付归档 `archive_release.py` | 生成归档并校验 manifest；含本地覆盖/符号链接/审计目录 | 排除本地覆盖与符号链接；SHA256 一致；含预期目录 | `test_p3_delivery.py`、`test_review_high_archive.py`（3 项） | 通过/跳过 |
| TC-OPS-06 | CLI `set --dry-run` / `policy check` / `read --raw` | 预演允许/拒绝/确认；策略自检；读原始字；读失败退出码 | 输出判定与理由且不落盘；退出码 0/1/2 语义正确；原始字与 `read_at` 可见 | `test_cli_dry_run.py`（4 项）、`test_cli_policy.py`（3 项）、`test_p2_drills.py::test_cli_read_exits_nonzero_on_read_failure` | 通过 |
| TC-OPS-07 | CLI 急停 | `switchboard stop` / `stop --device` | 覆盖全部可写输出并回读；`--device` 只停指定设备 | `test_p2_drills.py::test_cli_estop_opens_every_writable_output`、`test_hardware_check.py::test_estop_honors_device_filter` | 通过 |
| TC-OPS-08 | 故障演练 | 设备离线、从站异常码、写传输失败、回读不一致、审计不可写、确认 token 重放 | 回执与审计字段符合语义（拒绝/失败/verify_mismatch/降级），不静默成功 | `test_fault_drills.py`（6 项） | 通过 |
| TC-OPS-09 | 问答库语料校验 | `qa_suite.py --dry-run` 与执行用例；注入副作用写入失败 | 语料与配置引用一致；未执行调用不计满足；副作用写入使用例失败；仅瞬时厂商错误重试 | `test_qa_library.py`（14 项）、`test_review_medium_scripts.py::test_qa_alignment_supports_defaulted_skill_args`、`test_qa_unexecuted_attempt_does_not_satisfy_expected_call`、`test_qa_validate_checks_optional_calls_args`、`test_qa_retry_only_for_transient_vendor_errors` | 通过 |
| TC-OPS-10 | 密钥存储 | 凭据库可用/不可用；env 优先；清除；迁移明文 | 密钥优先系统凭据库；写入失败不静默降级；env 覆盖；清除/迁移正确 | `test_secrets.py`（9 项） | 通过 |
| TC-OPS-11 | 本地设置覆盖层 | 保存/删除 provider、默认项切换、坏配置不写盘 | 合并覆盖层正确；基线文件不被改写；非法配置返回错误且不改密钥 | `test_settings.py`（23 项）、`test_review_medium_core.py` 前 8 项 | 通过 |
| TC-OPS-12 | 自检 `selftest` | 连续执行 `switchboard selftest` 两次（真实配置） | 每次 9/9；不写共享急停闩锁/调度库/历史库；第二次不被前次闩锁阻断 | `test_security.py::test_selftest_does_not_touch_shared_estop_or_schedule_state` + 手工实测 | 通过 |

### 3.13 安全专项（TC-SEC，摘要）

完整用例表、攻击面分析与处置见 [`docs/security-testing.md`](security-testing.md)；自动化在 `tests/test_security.py`（23 个用例函数 / 68 项参数化实例）。

| 编号 | 用例名称 | 预期结果 | 自动化对应 | 结果 |
|---|---|---|---|---|
| TC-SEC-01 | 配置 token 后全 API 鉴权 | 23 条 /api 路由无 Bearer 或错误 token 一律 401；静态页面可访问且不含状态 | `tests/test_security.py::test_every_api_route_requires_token_when_configured` 等 | 通过 |
| TC-SEC-02 | CSRF / DNS rebinding | 跨站 Origin、Sec-Fetch-Site: cross-site、非白名单 Host（含读接口）被 400/403 拒绝，状态不改变 | `test_cross_origin_state_change_is_rejected` 等 | 通过 |
| TC-SEC-03 | 密钥不泄露 | 环境变量/存储密钥不出现在 /api/models、/api/settings/providers、错误文本；探测不改写同源地址 | `test_env_api_keys_are_never_echoed_in_responses`、`test_probe_refuses_foreign_origins_for_stored_key` | 通过 |
| TC-SEC-04 | 路径遍历与参数注入 | 静态资源 `../`/编码反斜杠、会话 id 遍历、provider 名遍历、未知字段/错误类型一律拒绝 | `test_static_files_reject_path_traversal` 等 | 通过 |
| TC-SEC-05 | SQL 控制台护栏 | ATTACH/DETACH/LOAD_EXTENSION/VACUUM INTO/writable_schema 被 400；写语句必须 `confirm_write=true` | `test_history_sql_blocks_file_and_extension_escape`、`test_history_sql_write_needs_explicit_confirmation` | 通过 |
| TC-SEC-06 | 资源与错误边界 | 聊天气泡上限 16000 字符、session/provider/model 128 字符；请求体整体上限 1 MiB（声明超长与分块流式均 413）；查询上限钳制；内部异常不泄露堆栈/路径；非有限数写入被拒 | `test_chat_message_size_is_bounded`、`test_request_body_size_is_limited`、`test_internal_errors_do_not_leak_tracebacks` 等 | 通过 |
| TC-SEC-07 | 响应头加固 | 页面、API、401、500 响应均带 nosniff/X-Frame-Options/Referrer-Policy/CSP | `test_security_headers_are_present`、`test_security_headers_on_error_responses`、`test_internal_errors_do_not_leak_tracebacks` | 通过 |
| TC-SEC-08 | 自检状态隔离 | `selftest` 不触碰共享急停闩锁与调度库，可重复执行 | `test_selftest_does_not_touch_shared_estop_or_schedule_state` | 通过 |
| TC-SEC-09 | 确认与急停安全语义（既有） | 伪造/过期/重放 token 被拒；急停后旧 token 作废；跨进程急停闩锁生效；预览 token 不可执行 | `test_gateway.py`、`test_review_fixes.py`、`test_review_high_core.py`、`test_gateway_preview.py` 相关用例 | 通过 |

### 3.14 功能补充用例（TC-FN，2026-12-17 续）

新增 `tests/test_functional_*.py` 共 7 个文件 / 110 项，按功能模块补充边界与异常路径（不连接真实硬件、不联网）。

| 编号 | 用例范围 | 覆盖功能 | 自动化对应 | 结果 |
|---|---|---|---|---|
| TC-FN-01 | 核心领域模型 | `PointKind`/`DataType` 能力、`RiskLevel`/`WordOrder`、`finite_or_none`、`PointReading` 质量/序列化、`DeviceCommand` 值校验/指纹/不可变、`SceneStep` 互斥目标、`SceneConfig`、`PolicyDecision`/`SkillResult` 工厂 | `test_functional_models.py`（8 项） | 通过 |
| TC-FN-02 | 设备档案、传输与配置装载 | 档案描述脱敏与字序/非独占旗标、编解码与位宽边界、时长解析、`TransportConfig` 必填/描述、RTU `port` 归一化、设备/信号/场景/策略装载错误、短确认密钥拒绝、注册表 ID 不一致与连接失败、`probe`、Mock 故障注入/地址范围/生命周期、resolver 别名与空解析器、`InMemoryEstopState` | `test_functional_devices.py`（15 项） | 通过 |
| TC-FN-03 | 天气 | 配置组合与数值合法性、`condition_text` 映射、快照指标、坐标格式化、Open-Meteo 必填/可选/非法字段解析、规则优先级/边界/夹取说明、缓存与强制刷新/过期与未来时钟容差/跨天回退、Mock provider 时区日期、配置装载错误 | `test_functional_weather.py`（31 项） | 通过 |
| TC-FN-04 | 定时调度 | cron 日/周字段 OR 语义、通配前缀、闰日 8 年搜索、`matches_local`、非法字段、`parse_when` 带/不带时区与非法输入、`next_cron_run`、`ScheduleView` 隐藏授权细节、存储非法时区与缺失查询 | `test_functional_scheduling.py`（18 项） | 通过 |
| TC-FN-05 | 影子状态与 Skill | 陈旧/快照/描述/未来读数/监听去重、poller 去重与参数校验、广播器构造校验与关闭流、回执摘要各状态、百分比换算、严格参数模型、`list_devices`/`read_meter`/`set_switch`/`set_level`/`set_scene`/`emergency_stop`/`get_weather` 输入输出 | `test_functional_state_skills.py`（13 项） | 通过 |
| TC-FN-06 | 历史、设置、审计与模型适配 | `ChatStore` 存取/重命名/删除/事件/损坏 transcript、SQL 拆分与分类、禁用语句、provider 来源与密钥来源、运行时配置默认与非法值、`AuditRecord` JSONL 往返/坏行/旧格式、OpenAI 消息翻译/载荷开关/错误响应/工具参数解析 | `test_functional_ops_data.py`（11 项） | 通过 |
| TC-FN-07 | 策略与 HTTP | 保留/非法规则 ID、重复 ID、阈值/时长校验、range 与互锁条件形状、确认策略指纹、预演 token 不可确认、`GET /api/scenes` 列表与未知场景 POST | `test_functional_policy_http.py`（14 项） | 通过 |
| TC-FN-08 | 天气配置、自动任务规划与展示 | `display`/`auto_plan` 默认值与非法组合、cron 校验、`public_dict`；规划器预览/幂等/关闭/人工取消不重建；`POST /api/schedules/plan`、启动自动规划开关、`/api/weather` 成功/上游失败/未配置；Agent `plan_weather_schedule`；CLI `schedule plan`；前端 `useWeather` 轮询/停用/在途失效与对话框右上角天气徽标 | `test_weather_auto_plan.py`（31 项）、`frontend/tests/weather.test.ts`（10 项） | 通过 |
| TC-FN-09 | 定时任务 Web 面板 | 展示辅助（状态/动作名、参数摘要、按任务时区格式化、计划描述）；`useSchedules` 轮询/停用/在途失效、后台轮询不切换 loading、禁用与错误响应、批准/取消/规划/并发守卫与超时结果未知提示、执行记录按任务读取/并发只采纳最后响应、stop 清理在途请求与加载状态；`SchedulePanel` 任务状态/参数/时间渲染、停用标记、需重新批准隐藏失效批准信息、未启用/调度器未运行/读取失败/空列表提示、确认后批准取消、急停禁用批准、续期/已取消按钮、刷新/规划事件与 busy 禁用、执行记录折叠四态、跨任务最近执行记录 | `frontend/tests/schedules.test.ts`（21 项） | 通过 |

## 4. 自动化用例分布（收集口径）

`.venv/Scripts/python -m pytest --collect-only -q` 共 **880 项 / 65 个文件**（2026-12-17 口径；下表为 2026-12-16 分项分布快照）：

| 领域 | 测试文件（项数） |
|---|---|
| 档案与字序 | `test_profile.py` 14、`test_word_order.py` 7、`test_word_order_probe.py` 6 |
| 策略与热更新 | `test_policy_rules.py` 8、`test_policy_reload.py` 7、`test_policy_watch_points.py` 3、`test_cli_policy.py` 3、`test_audit_events.py` 5 |
| 网关/急停/确认 | `test_gateway.py` 22、`test_gateway_preview.py` 6、`test_review_fixes.py` 32、`test_review_high_core.py` 20、`test_fault_drills.py` 6、`test_cli_dry_run.py` 4 |
| 状态/推送 | `test_state.py` 12、`test_state_stream.py` 8、`test_server_events.py` 2 |
| 审计/历史 | `test_audit.py` 8、`test_audit_cli.py` 16、`test_history.py` 16、`test_review_high_audit.py` 3 |
| 技能/场景/场景数据 | `test_resolver.py` 6、`test_scene.py` 7、`test_hospital_scenario.py` 9 |
| Agent/模型 | `test_agent.py` 13、`test_review_medium_agent.py` 7、`test_review_high_llm_history.py` 9 |
| HTTP/设置/密钥 | `test_server.py` 25、`test_settings.py` 23、`test_secrets.py` 9、`test_review_medium_server_skills.py` 19 |
| 调度/天气 | `test_schedules.py` 28、`test_weather.py` 17、`test_review_high_scheduling.py` 8、`test_review_medium_scheduling.py` 11、`test_review_low_gaps.py` 3 |
| 传输/协议模拟/工具 | `test_modbus_transport.py` 27、`test_p1_simulation.py` 6、`test_p1_rtu_simulation.py` 3、`test_sim_device.py` 4、`test_hardware_check.py` 6、`test_field_rehearsal.py` 1、`test_p2_drills.py` 4、`test_p2_fixes.py` 15、`test_p3_delivery.py` 1、`test_qa_library.py` 14、`test_cli_policy.py` 3 |
| 安全 | `test_security.py` 68 |
| 审查回归（跨模块） | `test_review_medium_core.py` 20、`test_review_medium_runtime.py` 34、`test_review_medium_scripts.py` 15 |
| 前端（Vitest） | `frontend/` 20 文件 / 138 项（2026-12-17 定时任务面板口径；新增 `schedules.test.ts` 21 项） |
| 功能补充（2026-12-17 续） | `test_functional_models.py` 8、`test_functional_devices.py` 15、`test_functional_weather.py` 31、`test_functional_scheduling.py` 18、`test_functional_state_skills.py` 13、`test_functional_ops_data.py` 11、`test_functional_policy_http.py` 14（合计 7 文件 / 110 项） |

> 完整逐条用例名可用 `.venv/Scripts/python -m pytest --collect-only -q` 导出，与上表口径一致。

## 5. 现场用例（未执行，不得写成通过）

| 编号 | 用例 | 现场步骤 | 通过标准 | 状态 |
|---|---|---|---|---|
| TC-FIELD-01 | TCP 真设备只读核对（P1.1） | 按档案连真机，全点 `read --raw`；`hardware_check.py --expect-raw` | 原始字/工程值与手册一致，`unit_id` 与地址基准确认 | 待硬件 |
| TC-FIELD-02 | TCP 真设备写入/回读/审计/急停（P1.2、P2.4） | 只在备用回路执行安全点写；查回读、审计 JSONL；验证 `stop` 与 `/api/estop` | 回读一致、审计可查、急停断开全部可写输出 | 待硬件 |
| TC-FIELD-03 | 现场字序核对（M6.1 / P1.5） | 用已知寄存器跑 `word_order_probe.py`；必要时改档案复测 | 判定与实际设备一致 | 待硬件 |
| TC-FIELD-04 | RTU 单从站、多从站、断线重连（M6.3 / P1.3–P1.4） | 记录串口参数；同口不同 `unit_id`；拔插串口 | 读写正确；读重试成功；写不重放 | 待硬件 |
| TC-FIELD-05 | 多主站最小方案（M6.6 / P1.6） | 档案 `exclusive_write: false`，现场 PLC 并发改写 | 回读不一致仅出 `warning`，审计带 `warning`，不误判故障 | 待现场 |
| TC-FIELD-06 | 8h 连续运行（M6.5 / P2.1） | poll 1s 连续读写 8h，记录内存/Task/审计轮转 | 无泄漏、轮转正常、审计完整 | 待现场窗口 |
| TC-FIELD-07 | 现场审计抽查与导出（P2.3） | 抽取 10 条与操作日志核对；CLI 导出 | 逐条对得上；导出文件可读 | 待现场 |
| TC-FIELD-08 | 物理急停按钮（P2.4） | 现场按物理按钮；核对设备状态与 CLI/HTTP 急停语义 | 物理断开生效；三条路径一致 | 待现场 |
| TC-FIELD-09 | 验收记录归档（P3.4） | 填写 `docs/acceptance-record-template.md` 并归档 | 签字齐全、证据入包 | 待现场 |

## 6. 维护约定

1. 新增行为先补自动化用例（`tests/test_*.py`），再在本表登记编号与对应函数；不要只写文档不写测试。
2. 修 bug 必须留下可复现该 bug 的回归用例（参考 `tests/test_review_*.py` 的组织方式）。
3. 现场项只有拿到现场证据后才可改状态；模拟证据（`test_p1_simulation.py` 等）只用于离线回归，不替代现场验收。
4. 每轮改动后执行 `scripts/check.py --full` 与 `docs/security-testing.md` 中的安全扫描命令，更新 §1.1 的结果与日期。
