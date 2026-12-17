# switchboard 安全性测试报告（v1 离线范围）

| 项目 | 内容 |
|---|---|
| 报告日期 | 2026-12-16（2026-12-17 复测补记见 §2 前注） |
| 代码基线 | `main` @ `d3bd7bb` + 2026-12-17 修复（工作区未提交） |
| 测试对象 | `src/switchboard`（CLI / HTTP / Agent / 网关 / 设备层 / 调度 / 历史 / 工具脚本） |
| 方法 | 威胁建模 + 手工代码审查 + 静态扫描（Bandit）+ 依赖漏洞扫描（pip-audit）+ 动态安全回归（`tests/test_security.py`，ASGI 进程内） |
| 结论 | 离线软件面未发现未修复的高危问题；本轮修复 1 个中高危状态污染缺陷，以及若干低/中危加固项（字段与请求体上限、安全响应头含 500/413、自检状态隔离、运行时断言、Bandit 误报标注）；残余风险见 §6（均为 v1 单用户本地部署边界内已接受项）；真机/物理急停安全未验证（现场项） |

> 说明：本报告只声明**实际执行过**的命令与输出。没有真机、真实串口或物理急停按钮的验证结果，不写成通过。

## 1. 资产与信任边界

| 资产 | 说明 | 主要威胁 |
|---|---|---|
| 设备写入能力 | 经 `CommandGateway.write()` 控制机房用电设备 | 未授权调用、绕过策略/确认、急停被绕过 |
| 确认通道 | `require_confirm` 签发的 HMAC token | 伪造、重放、跨请求迁移、急停后重放 |
| 模型 API 密钥 | 环境变量 / 系统凭据库 / 本地覆盖层 | 响应或日志回显、被探测接口外带到第三方地址 |
| 审计记录 | `audit/*.jsonl`（轮转、事件、降级标记） | 静默丢失、伪造、篡改 |
| 历史与 SQL 控制台 | 对话记录、遥测 SQLite、人工 SQL | SQL 越界读写文件、路径遍历、注入 |
| 策略与调度配置 | `policy.yaml`、`schedules.db`、审批授权 | 热更新失败清空策略、无人值守绕过确认 |
| HTTP 会话面 | 默认只监听 `127.0.0.1` 的 Web/API | 恶意网页跨站调用、DNS rebinding、局域网未授权 |

**信任边界**：单用户本机部署（回环监听）；浏览器页面视为不可信来源，需 Host/Origin 校验；局域网暴露必须配置 `SWITCHBOARD_TOKEN`（否则启动 fail-closed）；本机同用户进程默认被信任（v1 范围外）。

## 2. 执行记录（2026-12-16）

> 2026-12-17 复测：`pytest -q` 879 passed + 1 skipped（共 880 收集）；`ruff` 与
> `mypy src/switchboard` 全绿；前端 vitest 18 文件 / 106 项、`npm run build` 通过。
> 本轮修复了探测接口沿环境变量外泄的草稿绕过、422 校验错误回显提交值、确认
> token 伪造「人工确认：」理由、`/api/confirm` 异常丢失待确认项、`/api/chat`
> 排队饿死其它会话；`tests/test_security.py` 现为 23 个函数 / 68 项。下表保留
> 2026-12-16 当日原始执行记录。

| 检查 | 命令 | 结果 |
|---|---|---|
| 安全回归测试 | `.venv/Scripts/python -m pytest tests/test_security.py -q` | **68 passed**（23 个用例函数） |
| 全量回归 | `.venv/Scripts/python scripts/check.py --full` | pytest **621 passed, 1 skipped**；ruff / mypy / qa 语料 / selftest 9/9 / 前端 84 项全绿 |
| 源码静态扫描 | `uvx bandit -r src/switchboard -q` | **0 个告警、无 stderr 噪声**（整改前 12 个：8 个 B608、1 个 B105、3 个 B101；处置见 §4） |
| 工具脚本扫描 | `uvx bandit -r scripts -q` | 7 个提示项（subprocess 调用 5、绑定 `0.0.0.0` 2），复核为离线工具的预期行为（§4.3） |
| 运行时依赖扫描 | `uv export --frozen --no-emit-project -o reqs.txt && uvx pip-audit -r reqs.txt` | **No known vulnerabilities found**（221 行依赖清单） |
| 全量 extras 扫描 | `uv export --frozen --no-emit-project --all-extras -o reqs-all.txt && uvx pip-audit -r reqs-all.txt` | 因 PyPI 网络超时未完成（886 行）；运行时依赖单独扫描已通过，记录为未完成项 |

> `bandit` / `pip-audit` 通过 `uvx` 临时运行，不写入项目依赖；首次执行需要网络拉取工具包。

## 3. 安全测试用例与结果

### 3.1 认证与访问控制

| 编号 | 用例 | 步骤 | 预期 | 自动化 | 结果 |
|---|---|---|---|---|---|
| SEC-01 | 全 API 鉴权覆盖 | 配置 `SWITCHBOARD_TOKEN`，对 23 条 `/api` 路由（GET/POST/PUT/DELETE，含 SSE `/api/events`）发无 token 与错误 token 请求 | 全部 401，不进入处理器 | `test_every_api_route_requires_token_when_configured`（参数化 23 条） | 通过 |
| SEC-02 | Bearer 精确匹配 | 测试缺前缀、多空格、尾随空格、前缀/后缀截断、错误 scheme | 全部 401；正确值 200 | `test_bearer_token_matching_is_exact` | 通过 |
| SEC-03 | 静态页面不泄露状态 | 配 token 后 GET `/` | 200 且只含页面壳，无 token/状态 | `test_static_assets_stay_public_but_carry_no_state` | 通过 |
| SEC-04 | 非回环监听 fail-closed | `bind=0.0.0.0` 且未设 token 环境变量启动；`--host` 覆盖场景 | 启动/构造被拒；配置 token 后强制校验 | `test_server.py::test_non_loopback_without_token_refuses_to_start`、`test_host_override_uses_effective_bind_for_auth`、`test_host_override_without_token_refuses_to_start`、`test_non_loopback_requires_bearer_token` | 通过 |

### 3.2 CSRF、Origin 与 DNS rebinding

| 编号 | 用例 | 步骤 | 预期 | 自动化 | 结果 |
|---|---|---|---|---|---|
| SEC-05 | 跨站写请求拒绝 | 对 `POST /api/estop` 带 8 种恶意 Origin（他域、他端口、后缀伪造、`null`、`file://`、`javascript:` 等） | 全部 403，且 `halted` 仍为 false | `test_cross_origin_state_change_is_rejected`（参数化 8 条） | 通过 |
| SEC-06 | `Sec-Fetch-Site` 防护 | 带 `sec-fetch-site: cross-site` 的写请求 | 403 | `test_server.py::test_cross_site_state_change_is_rejected` | 通过 |
| SEC-07 | 同源放行 | 同端口 Origin（含 `Sec-Fetch-Site: same-origin`） | 200 | `test_same_origin_with_explicit_port_is_allowed`、`test_loopback_origin_port_is_checked` | 通过 |
| SEC-08 | DNS rebinding（读接口同样拦截） | GET `/api/state`、`/api/devices` 带 4 种非白名单 Host | 400，不返回数据 | `test_untrusted_host_is_rejected_for_reads_too`（参数化 4 条） | 通过 |
| SEC-09 | 合法 Host 变体 | `LOCALHOST:8080`、`127.0.0.1:8080` | 200（大小写/端口规范化） | `test_localhost_with_port_or_uppercase_is_accepted` | 通过 |

### 3.3 密钥与敏感信息

| 编号 | 用例 | 步骤 | 预期 | 自动化 | 结果 |
|---|---|---|---|---|---|
| SEC-10 | 环境密钥不回显 | 设置 `FAKE_KEY`，请求 `/api/health`、`/api/models`、`/api/settings/providers`、`/api/devices`、`/api/state` | 响应文本均不含密钥明文 | `test_env_api_keys_are_never_echoed_in_responses` | 通过 |
| SEC-11 | 探测接口防密钥外带 | 已存密钥 + 草稿改 `base_url` 到换协议/换端口/他域/子域前缀地址 | 拒绝探测（`ok:false`），错误文本不含密钥 | `test_probe_refuses_foreign_origins_for_stored_key`（5 种地址） | 通过 |
| SEC-12 | `extra_headers` 掩码 | 配置含 `Authorization` 等敏感头，GET/PUT 设置接口 | 只返回 `***` 掩码 | `test_review_medium_server_skills.py::test_provider_extra_headers_are_masked_in_get_and_put` | 通过 |
| SEC-13 | 本地文件密钥不落审计 | 读取/写入配置与审计响应 | `LLMConfig.api_keys` 不序列化、不进入日志与响应 | `test_settings.py::test_settings_never_returns_key`、`test_secrets.py`（9 项） | 通过 |

### 3.4 输入与文件边界（遍历、注入、资源）

| 编号 | 用例 | 步骤 | 预期 | 自动化 | 结果 |
|---|---|---|---|---|---|
| SEC-14 | 静态资源路径遍历 | GET `/static/..%2Fserver.py`、编码 `%2e`、`assets` 越级、编码反斜杠、`//etc/passwd` 等 6 种 | 400/404；响应不含源码/系统文件内容 | `test_static_files_reject_path_traversal`（参数化 6 条） | 通过 |
| SEC-15 | 会话 id 遍历 | GET/DELETE `/api/history/sessions/..%2F..%2Fetc%2Fpasswd`、`..%5Cserver.py` | 404 或 400，不读写任意文件 | `test_history_session_id_traversal_is_not_found`、`test_history.py::test_chat_store_rejects_unsafe_session_id` | 通过 |
| SEC-16 | provider 名遍历/非法字符 | PUT `/api/settings/providers/..%2Fevil`、`..%5Cevil`、`evil.name`、`evil%20name` | 400/404/422；不写出非法覆盖条目 | `test_provider_name_with_traversal_is_rejected` | 通过 |
| SEC-17 | SQL 控制台越界语句 | 提交 ATTACH、DETACH、`load_extension`、VACUUM INTO、多语句混入、PRAGMA writable_schema（含引号/反引号/方括号/带 schema 前缀变体） | 400；不执行 | `test_history_sql_blocks_file_and_extension_escape`（参数化 7 条）、`test_review_medium_runtime.py::test_forbidden_writable_schema_cannot_be_quoted_around` | 通过 |
| SEC-18 | SQL 写语句确认门槛 | 不带 `confirm_write` 执行 CREATE/UPDATE；再带 `confirm_write=true` 执行 | 首次 `ok:false requires_confirmation` 且未执行；确认后执行并记修改日志 | `test_history_sql_write_needs_explicit_confirmation`、`test_history.py::test_sql_write_is_logged_and_drops_deleted_live_session` | 通过 |
| SEC-19 | 请求体字段与类型混淆 | 给 `/api/chat`、`/api/history/sql` 等塞未知字段、错误类型、非法枚举、越界 code | 400/404/422，不静默接受 | `test_request_models_reject_unknown_fields_and_wrong_types` | 通过 |
| SEC-20 | 资源上限（DoW/成本放大） | 空消息、16001 字符消息、16000 字符消息；`limit=1000000`/`-5`/`abc`；`window_s=100000` | 超限/非法 422；合法上限接受；查询上限被钳制 | `test_chat_message_size_is_bounded`、`test_query_limits_are_clamped_or_validated` | 通过 |
| SEC-21 | 非有限数写入 | `/api/mock/seed` 原始 JSON 发送 `NaN`、`Infinity`、`-Infinity` | 400/422，且状态值不变 | `test_nonfinite_seed_value_is_rejected_without_changing_state`、`test_review_fixes.py::test_nonfinite_values_are_rejected_before_encoding` | 通过 |
| SEC-22 | 内部错误不回显堆栈 | 令 `/api/state` 内部抛含路径的异常 | 500，响应文本无异常信息/路径/Traceback | `test_internal_errors_do_not_leak_tracebacks` | 通过 |
| SEC-23 | YAML 安全装载 | 代码审查 + 静态扫描：所有配置装载均使用 `yaml.safe_load` | 不存在 `yaml.load`/`unsafe_load`/`pickle`/`eval` 执行链 | 代码审查（`config.py`、`settings.py`、`weather/config.py`、`sim_device.py`）；Bandit 无 B301/B506/B307 | 通过 |

### 3.5 确认通道、急停与策略完整性

| 编号 | 用例 | 预期 | 自动化（既有回归） | 结果 |
|---|---|---|---|---|
| SEC-24 | 确认 token 绑定设备/点/值/规则/签发时刻/风险/actor/reason/过期时刻 | 任一字段不符或过期、重放一律拒绝 | `test_gateway.py::test_confirm_token_roundtrip`、`test_fault_drills.py::test_confirm_token_replay_is_rejected`、`test_review_high_core.py` | 通过 |
| SEC-25 | 确认复核使用**当前**策略 | 签发后新增确认规则/互锁变化/量程变化/策略重载 → `confirm()` 拒绝 | `test_gateway_preview.py::test_confirm_cannot_bypass_a_newly_added_confirm_rule`、`test_review_high_core.py::test_confirm_recheck_uses_original_high_risk_for_new_rule` | 通过 |
| SEC-26 | 预览 token 不可执行、预览无副作用 | 预览不写硬件/审计/状态；预览 token 确认被拒 | `test_gateway_preview.py`（6 项） | 通过 |
| SEC-27 | 急停独立于模型与队列；闩锁后拒绝一切普通写与旧 token；复位需显式调用并记审计 | 急停不调用 LLM、不等普通写锁；旧 token/跨进程写入被拒；`/api/resume` 留事件 | `test_review_fixes.py`、`test_review_high_core.py::test_shared_estop_latch_blocks_other_gateway_process`、`test_server.py::test_estop_works_without_any_model`、`test_review_medium_server_skills.py::test_resume_records_audit_event` | 通过 |
| SEC-28 | 热更新不允许 fail-open | 坏 YAML/坏引用/缺失/空规则全部拒绝，旧策略继续生效 | `test_policy_reload.py`（7 项） | 通过 |
| SEC-29 | 定时任务授权不可绕过策略 | 授权仅跳过签发它的确认规则；量程/策略指纹/急停代次变化即失效 | `test_schedules.py::test_task_grant_skips_confirmation_but_not_range_or_policy_changes`、`test_estop_generation_invalidates_task_grant_even_after_reset` | 通过 |

### 3.6 响应头与配置加固

| 编号 | 用例 | 预期 | 自动化 | 结果 |
|---|---|---|---|---|
| SEC-30 | 安全响应头 | 页面、API、401 错误响应均含 `X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、`Referrer-Policy: no-referrer`、CSP（`default-src 'self'`、`frame-ancestors 'none'` 等） | `test_security_headers_are_present`、`test_security_headers_on_error_responses` | 通过 |

### 3.7 自检状态隔离

| 编号 | 用例 | 预期 | 自动化 | 结果 |
|---|---|---|---|---|
| SEC-31 | `switchboard selftest` 不污染共享急停/调度/历史状态 | 连续执行两次均成功；不创建/修改共享 `estop_state.db`、调度库与历史库；审计仍写配置路径 | `test_selftest_does_not_touch_shared_estop_or_schedule_state` | 通过（修复后） |
| SEC-32 | 请求体整体字节上限（1 MiB） | `Content-Length` 超限请求在进入处理器前 413；分块/流式传输按实际字节计数同样 413；413 带安全头；正常请求不受影响 | `test_request_body_size_is_limited` | 通过 |

## 4. 发现与处置

| ID | 严重度 | 发现 | 根因 | 处置 | 状态 |
|---|---|---|---|---|---|
| F-01 | 中高 | 运行 `switchboard selftest` 后，共享急停闩锁 `schedules/estop_state.db` 被留在 `halted=1`，且 `emergency_stop` 钩子会推进急停代次并撤销已批准定时任务；下一次 selftest / `serve` 的所有写入被 `estop_latch` 拒绝（本轮在 `check.py --full` 第二次验证时实测复现） | `cli._selftest` 直接用 `config/runtime.yaml` 构造运行时，调度器开启 → 注入 `SqliteEstopState` 与急停钩子；自检最后一步是急停且未隔离状态 | `_selftest` 构造运行时显式关闭调度器与使用历史（急停改为进程内状态、不挂调度库钩子、不打开生产历史库）；审计仍走配置路径以保留「审计未降级」检查；回归用例 `test_selftest_does_not_touch_shared_estop_or_schedule_state` 断言不创建共享急停库/调度库/历史库；手工重置状态后连续两次 selftest 均 9/9 且 `halted=false` | 已修复 |
| F-02 | 中 | `POST /api/chat` 的 `message` / `session_id` 无长度上限，单个请求可写入超长内容进入模型上下文与历史库（内存/费用放大） | `ChatRequest` 仅 `min_length=1` | 新增上限 `MAX_CHAT_MESSAGE_CHARS=16_000`、`MAX_SESSION_ID_CHARS=128`，超限 422；用例 `test_chat_message_size_is_bounded` | 已修复 |
| F-03 | 低 | `ChatRequest` 未禁止未知字段，界面字段拼错会被静默忽略 | 未设置 `model_config = ConfigDict(extra="forbid")` | 加 `extra="forbid"`（与 `SqlRequest`/`ProviderEditRequest` 一致）；用例 `test_request_models_reject_unknown_fields_and_wrong_types` | 已修复 |
| F-04 | 低 | HTTP 响应缺少常见安全头（可被 iframe 嵌套、MIME 嗅探；无 CSP 纵深防御） | 未设置响应头中间件 | 新增最外层中间件统一附加 nosniff / X-Frame-Options / Referrer-Policy / CSP（Vue 构建产物无内联脚本，已核对 `frontend/` 无 `v-html`/`eval`/外部资源）；用例 `test_security_headers_*` | 已修复 |
| F-05 | 低 | 运行时代码有 3 处 `assert`（`scheduling/store.py:527`、`transport/_modbus.py:296/317`）；`python -O` 下断言消失，失效路径会退化为其他异常 | 依赖 assert 做不变量检查 | 改为显式 `if … is None: raise ScheduleError/TransportError` | 已修复 |
| F-06 | 提示 | Bandit 报 8 个 B608（SQL 字符串拼接）与 1 个 B105（"hardcoded password"） | B608：`history.py` 的 where 片段与 `store.py` 的 `_COLUMNS`/`sets` 均为代码内常量列名，值全部走 `?` 参数化；B105：`CONFIRM_SECRET_ENV` 是环境变量名而非口令 | 逐条代码复核确认无用户输入进入 SQL 文本；在对应行标注 `# nosec` 并在相邻普通注释写明「仅常量列名/条件，值全参数化」，使基线可清零（`bandit -r src/switchboard` = 0） | 已复核/标注 |
| F-07 | 提示 | Bandit 对 `scripts/` 报 7 项：`subprocess` 调用 5 项、绑定 `0.0.0.0` 2 项 | 离线演练脚本需要拉起 `sim_device.py`/`field_rehearsal.py` 子进程；模拟从站需允许 `--host 0.0.0.0` 给局域网真机联调用（默认仍是 `127.0.0.1`） | 复核为测试/演练工具的预期行为，不纳入生产 `src` 扫描门；使用时需由操作者显式传参 | 已复核（接受） |
| F-08 | 观察 | 回环 Origin 校验对 `https://127.0.0.1:<port>` 与 `http://127.0.0.1:<port>` 同等接受（未比较 scheme） | `_origin_allowed` 只比较主机名与端口 | 评估：需本机已有进程能在该端口提供 TLS 页面才能利用，本机同用户进程已在信任边界内；改动可能影响 TLS 反代部署，本轮不改，记录为接受项 | 接受（低） |
| F-09 | 低 | （代码审查）未捕获异常产生的 500 响应没有安全头：`ServerErrorMiddleware` 在用户中间件之外，`_security_headers` 覆盖不到 | 安全头中间件只包住正常返回的响应；异常向上穿过中间件，由外层生成纯文本 500 | 注册 500 异常处理器 `_internal_error`，返回固定通用文案并附带 `_SECURITY_HEADERS`；`test_internal_errors_do_not_leak_tracebacks` 增加 500 响应头断言（已实测 500 带 nosniff/CSP） | 已修复 |
| F-10 | 低 | （代码审查）`ChatRequest.provider` / `model` 无长度上限；查找失败时错误文本会原样回显超长输入（反射放大，非 XSS） | 只给 `message` / `session_id` 加了上限 | `provider` / `model` 同样限 128 字符，并补边界用例（超长 422） | 已修复 |
| F-11 | 提示 | （代码审查）`# nosec B608` 若无人文理由，后来者在同一语句拼入外部输入会被静默放行；Bandit 对带测试号的 nosec 行号映射会打印 `nosec encountered … no failed test` 提示（stderr 噪声，exit 0、无 finding） | 标注时只写了 `# nosec`；多行 SQL 的行号归属与注释行对不上 | 在 8 处 SQL 拼接与 1 处 B105 旁补普通注释说明「仅常量列名/条件，值全参数化」；改用不带测试号的 `# nosec` 后 `uvx bandit -r src/switchboard -q` 输出为空、exit 0，噪声消除（改动这些行仍会触发评审注释提醒） | 已修复 |
| F-12 | 中 | （代码审查）请求体整体无字节上限：`max_length` 在 FastAPI 解析完整个 JSON 之后才生效，超大 JSON 在解析阶段占用内存 | 只有字段级校验 | 新增 ASGI 中间件 `_RequestBodyLimitMiddleware` + `MAX_REQUEST_BODY_BYTES = 1_048_576`：`Content-Length` 超限快速 413；POST/PUT/PATCH/DELETE 在进入路由前按实际字节缓冲计数，超限直接 413（不调用处理器，413 自带安全头）；GET/HEAD/OPTIONS 不预读；用例 `test_request_body_size_is_limited` 覆盖声明超长与 chunked 两条路径 | 已修复 |

### 4.1 新增/调整的代码点

- `src/switchboard/server.py`：`MAX_CHAT_MESSAGE_CHARS`、`MAX_SESSION_ID_CHARS`、`_SECURITY_HEADERS`、`ChatRequest` 上限与 `extra="forbid"`、`_security_headers` 中间件、`_internal_error` 500 处理器（异常响应同样带安全头）、`MAX_REQUEST_BODY_BYTES` 与 `_RequestBodyLimitMiddleware`（1 MiB 请求体上限）。
- `src/switchboard/cli.py`：`_selftest` 关闭调度器与使用历史构造运行时（隔离共享急停/调度/历史状态）。
- `src/switchboard/scheduling/store.py`、`src/switchboard/transport/_modbus.py`：`assert` 改为显式异常。
- `src/switchboard/history.py`、`src/switchboard/scheduling/store.py`、`src/switchboard/config.py`：误报行加 `# nosec` 标注。
- `tests/test_security.py`：23 个安全用例函数（68 项参数化实例）。

## 5. OWASP Top 10 / API 对照（摘要）

| 类别 | 本项目对应措施 | 验证 |
|---|---|---|
| A01 访问控制失效 | token 中间件覆盖全部 `/api`；回环 Host/Origin 校验；静态资源不含状态；路径遍历拒绝；定时任务批准需人工 | SEC-01~09、14~16 |
| A02 加密机制失效 | 确认 token 使用 HMAC-SHA256；Bearer 使用 `hmac.compare_digest`；密钥优先系统凭据库/环境变量，响应只回显是否设置 | SEC-10~13、24 |
| A03 注入 | SQL 控制台读写分类 + 危险语句拦截 + 参数化查询；YAML 全部 `safe_load`；Bandit 0 告警 | SEC-17~18、23；F-06 |
| A04 不安全设计 | 急停不经过 LLM/队列；确认复核按当前策略；策略/热更新 fail-closed；自检状态隔离 | SEC-25~29、31；F-01 |
| A05 安全配置错误 | 默认回环监听，非回环无 token 拒绝启动；统一安全响应头；敏感设置不回显；自检/脚本不写入密钥 | SEC-03~04、10~13、30 |
| A06 易受攻击组件 | 运行时依赖 `pip-audit` 0 已知漏洞（全量 extras 扫描因网络超时未完成） | §2 |
| A07 身份认证失效 | v1 不设账号体系（边界）；token 比较无短路、错误信息统一 401 | SEC-01~02 |
| A08 数据完整性失效 | 审计 JSONL 追加/轮转/降级标记/事件记录；本机文件可被同用户篡改（残余） | `test-audit` 系列 |
| A09 日志监控不足 | 写入/拒绝/急停/策略重载/任务批准均有审计与结构化日志；无集中监控告警（v1 边界） | `test_audit*.py` |
| A10 SSRF | 探测接口沿用已存密钥时限制同源；使用调用方新草稿密钥时可指向任意地址（操作者显式输入，属本地配置能力） | SEC-11 |

## 6. 残余风险与边界（明确接受/未覆盖）

1. **回环默认无认证**：默认 `127.0.0.1` 且未设置 `SWITCHBOARD_TOKEN` 时，本机任意进程可直接调用 `/api/*`（Host/Origin 只约束浏览器）。这是 v1 单用户设计；需要隔离同机其他用户/进程时，应设置 `SWITCHBOARD_TOKEN`（即使只监听本机也会强制校验）。文档与现场 runbook 需保持这一说明。
2. **无速率限制、无账号/RBAC、无多租户**：v1 明确不做；对外暴露前需要反向代理补认证与限流。`/api/history/sql` 的写确认（`confirm_write=true`）不是权限控制。
3. **审计与历史文件本地可篡改**：`audit/*.jsonl`、`history/`、`schedules/` 均为明文本地文件，依赖系统账户权限保护；没有签名链/远程副本。
4. **密钥明文降级**：未安装/不可用系统凭据库时，模型 API key 回落 `config/llm.local.yaml` 明文（已 gitignore，界面与 `key_state` 标出来源）。部署时建议安装 `keyring` 或改用环境变量。
5. **确认 token 单次性仅进程内**：多进程共享 `SWITCHBOARD_CONFIRM_SECRET` 时，同一 token 理论上可在每个进程各确认一次（`gateway.confirm()` 文档已注明），v1 采用“单进程提供确认入口”约束。
6. **失败次数/爆破**：确认 token 为 HMAC 签名且只在签发它的进程/会话 pending 集合内查找（未知 token 直接 404），但没有显式尝试次数限制；本机单用户场景风险低。
7. **CSP 允许 `style-src 'unsafe-inline'`**：Vue 内联样式需要；未使用 `unsafe-eval`，无内联脚本。
8. **现场安全未验证**：真实 Modbus TCP/RTU 设备、8h 运行、多主站并发、物理急停按钮与现场验收签字仍属未完成项；本报告不覆盖硬件侧的参数错误、接线/地址错误或物理急停失效风险（见 `docs/test-cases.md` §5）。
9. **全量依赖扫描未完成**：`--all-extras` 清单扫描因 PyPI 网络超时未完成，仅完成运行时依赖清单扫描（0 漏洞）。
10. **`selftest` 仍向配置的审计文件追加记录（设计取舍）**：自检用 73 条 `actor=selftest` 的模拟记录验证「审计未降级」（对应 completion-plan-2 R2 的验收方式），会在生产 `audit/audit.jsonl` 留下模拟急停/写入记录；这些记录可按 `actor=selftest` 区分，但不建议在生产排障前运行自检，或后续改为显式开关。

## 7. 复现命令

```bash
cd E:/switchboard

# 安全回归（应 68 passed）
.venv/Scripts/python -m pytest tests/test_security.py -q

# 全量质量门（pytest / ruff / mypy / qa 语料 / selftest / 前端）
.venv/Scripts/python scripts/check.py --full

# 静态扫描（应 0 告警）
uvx bandit -r src/switchboard -q

# 依赖漏洞扫描（运行时依赖）
uv export --frozen --no-emit-project -o reqs.txt
uvx pip-audit -r reqs.txt

# 手工验证自检不再残留急停闩锁
.venv/Scripts/switchboard selftest && .venv/Scripts/switchboard selftest
```
