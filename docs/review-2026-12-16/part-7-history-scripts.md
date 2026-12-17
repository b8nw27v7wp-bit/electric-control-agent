# Part 7 — 使用历史与现场/交付脚本审查

范围：`src/switchboard/history.py`、`scripts/{archive_release,check,field_rehearsal,hardware_check,qa_suite,sim_device,soak,word_order_probe}.py` 及对应测试。

说明：所有 SQL 绕过与 Python sqlite3 事务行为均在 `.venv` 解释器（Python 3.12）下对临时数据库实测确认。

## `src/switchboard/history.py`

### [MEDIUM] SQL 控制台禁用词漏掉带 schema 前缀的 `VACUUM ... INTO`
- **File**: src/switchboard/history.py:216-220, 439-451
- **Category**: security
- **Confidence**: high
- **Evidence**: `_FORBIDDEN_SQL` 只匹配 `re.compile(r"\bVACUUM\s+INTO\b", re.IGNORECASE)`。SQLite 语法允许 `VACUUM [schema-name] INTO filename`（schema 可为 `main`/`temp`，也可带引号）。实测：`forbidden_reason("VACUUM main INTO 'C:/.../out.db'")` 返回 `None`，`classify_sql(...)` 返回 `"write"`；在 sqlite3 上直接执行成功并真的写出了目标文件；`VACUUM temp INTO '...'` 同样成立。`docs/history-persistence.md` 明确承诺「拒绝 … `VACUUM INTO` … 不会 … 写出文件」，`server.py:1654-1656` 依赖 `forbidden_reason` 作为唯一拒绝闸门。
- **Failure scenario**: 用户在 SQL 控制台提交 `VACUUM main INTO 'E:/somewhere/evil.db'`（带 `confirm_write=true` 确认即可，确认本来只是 UI 提示）：`forbidden_reason` 放行，SQLite 在历史库目录之外创建任意新文件（内容为历史库副本）。这直接绕过了「只能操作历史数据库本身」的安全边界。
- **Suggested fix**: 在 `_visible_sql` 结果上改用能容忍可选 schema 名的匹配，例如 `re.compile(r"\bVACUUM\b(?:[^;]*?)\bINTO\b", re.IGNORECASE | re.DOTALL)`（或 `\bVACUUM\s+(?:(?:"[^"]*"|\[[^\]]*\]|`[^`]*`|[A-Za-z_][A-Za-z0-9_]*)\s*\.\s*)?(?:..."main"|...)` 精确写法），并确保 `main`/`temp`/引号形式全覆盖。
- **Tests**: 现有 `test_history.py:369` 只测 `VACUUM INTO 'x.db'`。补充参数化用例：`VACUUM main INTO 'x.db'`、`VACUUM temp INTO 'x.db'`、`VACUUM "main" INTO 'x.db'`、`VACUUM\nmain\nINTO 'x.db'` 均须 `forbidden_reason(...) is not None`。

### [MEDIUM] BOM 前缀绕过 `PRAGMA writable_schema` 与关键字解析
- **File**: src/switchboard/history.py:230-233, 341-349, 410-412, 439-451
- **Category**: security
- **Confidence**: high
- **Evidence**: `_PRAGMA_HEAD_RE` 使用 `^\s*PRAGMA...`，`_first_keyword` 使用 `\s*([A-Za-z_]+)`；Python 的 `str.strip()` / 正则 `\s` 都不把 U+FEFF（BOM）当空白。实测：`forbidden_reason("\ufeffPRAGMA writable_schema=1")` 返回 `None`（`_strip_comments` 后 `.strip()` 不去 BOM，`_pragma_head` 返回 `None`，`forbidden_reason` 的 PRAGMA 分支跳过），`classify_sql` 返回 `"write"`；在 sqlite3 上执行 `"\ufeffPRAGMA writable_schema=1"` 后 `PRAGMA writable_schema` 由 0 变成 1（SQLite 跳过输入开头的 BOM）。`split_sql` 用 `.strip()` 也保留 BOM，`execute_sql` 原样传给 sqlite 可执行。
- **Failure scenario**: SQL 控制台提交 BOM + `PRAGMA writable_schema=1`（`confirm_write=true`）→ 禁用词检查放行 → 打开 writable_schema，可任意篡改 `sqlite_master`（伪造/破坏 schema，进一步可注入视图/触发器定义）。`docs/history-persistence.md` 将 `PRAGMA writable_schema` 列为「一律拒绝」。
- **Suggested fix**: 在解析入口统一规范化：`_strip_comments` 或 `_pragma_head`/`_first_keyword` 中先 `sql.lstrip("\ufeff")`（或 `cleaned = _strip_comments(statement).replace("\ufeff", " ").strip()`）；同时 `classify_sql` 的默认返回值应为 write（现状已是 write，避免误判为 read）。
- **Tests**: 在 `test_review_medium_runtime.py:56-68` 的 writable_schema 参数化列表里加 `"\ufeffPRAGMA writable_schema=1"`、`"\ufeffPRAGMA main.writable_schema=1"`；并加 `forbidden_reason("\ufeffATTACH ...")` 仍被拦截的用例。

### [LOW] 引号标识符形式的 `load_extension` 绕过 `_FORBIDDEN_SQL` 正则
- **File**: src/switchboard/history.py:212-215, 377-389
- **Category**: security
- **Confidence**: high
- **Evidence**: `_visible_sql` 会把双引号/方括号/反引号标识符整体替换为空格；而 SQLite 允许把函数名写成引号标识符：`SELECT "load_extension"('x')`、`SELECT [load_extension]('x')` 都能解析为函数调用（实测 sqlite 走到 `load_extension` 函数，返回 `not authorized`）。因此 `forbidden_reason('SELECT "load_extension"(\'x\')')` 返回 `None`（已实测）。当前默认被 Python sqlite3 禁用扩展加载（`enable_load_extension` 默认 False），所以不直接可执行，但这是对显式禁用规则的绕过。
- **Failure scenario**: 若部署/环境启用了扩展加载（或更换 SQLite 构建），SQL 控制台的 `LOAD_EXTENSION` 禁止规则会被 `SELECT "load_extension"(...)` 绕过执行任意本地库加载。当前版本被 Python 默认关闭拦截，故列 low。
- **Suggested fix**: 在 `_strip_comments` 阶段保留引号标识符的「内容」用于关键字检查，或对 `_visible_sql` 的去引号版本另外检查 `load_extension`/`attach` 关键词；`_FORBIDDEN_SQL` 可对去除引号后的标识符文本再匹配一次。
- **Tests**: 增加 `forbidden_reason('SELECT "load_extension"(\'x\')') is not None`、`forbidden_reason('SELECT [load_extension](\'x\')') is not None`、以及确保合法列名 `SELECT "load_extension_count" FROM t` 不被误伤。

### [MEDIUM] 总功率点选择：精确后缀 `power_total` 匹配不到仓库配置，回退成任意单个 kW 点
- **File**: src/switchboard/history.py:1017-1021, 1219-1221
- **Category**: correctness
- **Confidence**: high
- **Evidence**: `_preferred(circuits, "power_total")` 用 `key.rsplit(".", 1)[-1] == preferred_point` 精确比点名。仓库真实配置 `config/devices/power_distribution_room.yaml:248-258` 的总功率点叫 `power_monitor_power_total`，不是 `power_total`，所以 `_preferred` 恒返回 `None`；随后 `if power is None and circuits: power = next(iter(circuits.values()))` 取第一个 kW 点。
- **Failure scenario**: 现场按 `docs/history-persistence.md` 的说明「现场有分回路 kW 点时自动纳入」增加第二个 `unit: kW` 点（例如第二块电表或分回路功率点）后，没有精确叫 `power_total` 的点 → `power_kw`、`peak_kw`、总累计电量 `energy_kwh` 全部只按插入顺序的第一个 kW 点计算（通常是配电房总功率或某个回路），不是总功率也不是各回路之和；电费/用电统计错误且无告警。
- **Suggested fix**: 明确总功率语义：优先匹配名称包含 `power_total` 的点（或配置显式指定 `total_power` 点）；若不存在总功率点且有多个 kW 点时对全部回路求和（单点时就是该点），不要静默取 `next(iter(...))`。如确实只能取一个点，则在样本/日志中标记 `power_source`。
- **Tests**: 现有 `test_history.py:169-209` 只用一个名为 `power_total` 的测试电表。新增：(1) 仓库命名 `power_monitor_power_total` 的总功率点应被识别为 total；(2) 两个 kW 点（无 total 点）时总功率为两者之和而不是任意一个；(3) 多设备各有 `power_total` 时的确定行为。

### [MEDIUM] `aggregate()` 用电量按 MAX−MIN 计算，累计量重置后时间窗电量严重高估
- **File**: src/switchboard/history.py:1120-1122, 1144-1152
- **Category**: correctness
- **Confidence**: high
- **Evidence**: `SELECT MIN(energy_kwh) ..., MAX(energy_kwh) ...`，随后 `energy = max(energy_max - energy_min, 0.0)`。累计量 `energy_kwh` 是单调递增计数器，正常时 MAX−MIN = 末值−首值；但 `TelemetryTotals._load_totals()`（1300-1335）在累计行损坏时**按从零开始处理**（`test_review_medium_runtime.py:130-143` 明确覆盖并接受该行为），之后 `record()` 从 0 重新累加，而旧的采样行仍保留在 `telemetry_samples` 里（保留 30 天）。
- **Failure scenario**: 历史采样中 energy 从 0 涨到 100；某次启动 `telemetry_totals` 行损坏被回退为 0，之后新采样 energy=0、1、2。此时查询最近 24h 的 `aggregate`：窗口同时含重置前的 90..100 和重置后的 0..2 → MIN=0、MAX=100 → `energy_kwh=100`，实际约 12。页面/LLM 得到虚高的用电量，直到旧采样被 30 天保留策略清掉。手动用 SQL 控制台改小 `telemetry_totals.energy_kwh` 也触发同一问题。
- **Suggested fix**: 不用全局 MIN/MAX，而是按 `t_ms, id` 排序对窗口内相邻样本求正增量之和：`SUM(CASE WHEN diff > 0 THEN diff END)`（SQLite 窗口函数 `LAG`），或至少取窗口首尾样本的 `energy_kwh` 并检测下降点分段累加；同时可记录一次 `reset_detected` 标记。
- **Tests**: 在 `test_history.py` 增加：写入若干样本 → 删除/改坏 totals 行并重建 `TelemetryStore` → 继续 `record()` → 对跨越重置点的窗口 `aggregate()`，断言电量约等于各段增量之和而非 MAX−MIN。

### [LOW] 回路累计量积分使用全局 `last_t` 与陈旧的 `circuit.last_kw`，断档判定对分回路失效
- **File**: src/switchboard/history.py:1237-1245 (`_integrate` 调用)，1224-1231
- **Category**: correctness
- **Confidence**: high
- **Evidence**: `seconds` 来自 `totals.last_t`（上一次**任意**采样时刻，每个样本都会前推），而 `circuit.last_kw` 只在 `for key, value in circuits.items()` 出现该回路时才更新，回路读数缺失时不会清空（与总功率不同：`totals.last_power_kw = power`，缺失时被置 None）。循环内对出现的每个回路一律用 `_integrate(circuit.last_kw, value, seconds, self.max_gap_s)`。
- **Failure scenario**: 回路 A 每 5s 采样一次，在 t0 值 10；t0+5…t0+100 读数质量变差（不在 `circuits`）但其他回路/总功率仍在采样，因此 `totals.last_t` 每次前推；t0+105 回路 A 恢复值 12：`seconds=5`（≤ max_gap_s=30）→ 仍把 100s 前的旧值 10 当上一时刻值积分 `(10+12)/2*5s`，断档保护失效且用过期值计费。期间若回路缺失较长，能量被错误地少量计入而不是跳过。
- **Suggested fix**: 为每个 `CircuitTotals` 记录 `last_t`（或至少记录 `last_seen_mono/ts`），`seconds` 用该回路自己的上次时刻并参与 `max_gap_s` 判定；或者在当前样本缺失该回路时把 `circuit.last_kw = None`（下次出现不积分）。
- **Tests**: 构造 `record(now=...)` 序列：t0 有 A=10、t1 无 A（其他回路存在）、t2（间隔 > max_gap_s）A=12 → 断言 A 的 `energy_kwh` 不增加；再补一个短间隔恢复用例断言只按实际间隔积分。

### [LOW] `telemetry_samples` 旧库迁移不是原子操作，中途崩溃会静默丢历史数据
- **File**: src/switchboard/history.py:517-551, 504-508
- **Category**: reliability
- **Confidence**: medium
- **Evidence**: `_migrate_telemetry_samples` 在 `with self.connect()` 内直接 `conn.executescript("ALTER TABLE telemetry_samples RENAME TO telemetry_samples_old; CREATE TABLE ...; INSERT ...; DROP TABLE telemetry_samples_old; ...")`。`sqlite3.executescript` 会先隐式 COMMIT 再逐条语句自动提交，不在单一事务里。而且 `HistoryDatabase.__init__` 先执行 `executescript(_SCHEMA)`（含 `CREATE TABLE IF NOT EXISTS telemetry_samples (id ...)`）。
- **Failure scenario**: 首次升级旧库时进程在 `ALTER TABLE ... RENAME` 之后崩溃（新表尚未创建）。下次启动：`executescript(_SCHEMA)` 看到 `telemetry_samples` 不存在 → 直接创建带 `id` 的空表；`_migrate_telemetry_samples` 检查 `"id" in columns` 通过并直接 return → 旧数据永远留在孤立的 `telemetry_samples_old` 表里，接口只看到空历史，没有任何报错。若崩溃发生在 CREATE 之后、INSERT 之前，同样跳过复制导致旧数据丢失。
- **Suggested fix**: 迁移放到显式 `BEGIN IMMEDIATE ... COMMIT` 事务中（不要用 `executescript`，逐条 `execute`），或使用新建临时表 `telemetry_samples_new` → 复制 → `DROP TABLE telemetry_samples` → `ALTER TABLE telemetry_samples_new RENAME TO telemetry_samples` 的幂等两步法（启动时检测 `telemetry_samples_old`/残留表并恢复）。
- **Tests**: 在 `test_review_medium_runtime.py:238-275`（迁移测试）旁新增故障注入：模拟 `ALTER TABLE RENAME` 已提交后（手工构造只有 `telemetry_samples_old` 的库）重新 `HistoryStore(tmp_path)`，断言旧数据被恢复而不是丢失；或 monkeypatch 使迁移中途抛错后再次初始化可恢复。

### [LOW] `execute_sql` 批量语句对 DDL 不是原子的，失败时部分生效且不留修改审计
- **File**: src/switchboard/history.py:603-667（尤其 609、626-650），server.py:1668-1683
- **Category**: correctness
- **Confidence**: high
- **Evidence**: `sqlite3.connect(self.path, timeout=5.0)` 使用默认 `isolation_level=""`（legacy 隐式事务）。Python 只为 DML（INSERT/UPDATE/DELETE/REPLACE）隐式 BEGIN，DDL/PRAGMA 语句在 autocommit 下执行。实测：在默认连接上执行 `CREATE TABLE b(y)` 后执行 `SELECT * FROM missing` 失败并 `rollback()`，表 `b` 仍然存在（`sqlite_master` 中可查到）。`server.py` 只在 `execute_sql` 正常返回后才 `store.log_change(...)` 写 `history_events`；抛 `HistoryError` 时直接返回 `{"ok": False, "error": ...}`，不写任何变更记录。
- **Failure scenario**: SQL 控制台提交 `CREATE TABLE tmp_cleanup(...); UPDATE typo_table SET x=1`（confirm_write=true）：`HistoryError` 返回失败，但 `CREATE TABLE` 已经落盘；用户以为整批未执行，且 `history_events` 没有 `sql` 记录，后续排查无痕。DELETE 与 INSERT 混批因隐式事务能回滚，DDL 混批则不能，行为不一致。
- **Suggested fix**: `execute_sql` 用 `isolation_level=None` 打开连接，并在执行语句前显式 `BEGIN IMMEDIATE`（或 `SAVEPOINT`），全部成功再 `COMMIT`，任何异常 `ROLLBACK`；保证「可多条语句」是单事务语义。若不想包裹只读语句，可只在 batch 含写语句时开事务（但调用方已做 classify，可在 execute_sql 内部按语句统一 `BEGIN`）。
- **Tests**: 增加 `execute_sql("CREATE TABLE t2(x); SELECT * FROM missing")` 后断言 `t2` 不存在；以及 HTTP `/api/history/sql` 失败后 `history_events` 无新增记录且 DDL 未生效。

### [LOW] `PRAGMA synchronous = NORMAL` 只在初始化连接生效，其余连接仍是 FULL
- **File**: src/switchboard/history.py:501-515（512-513），553-572
- **Category**: performance
- **Confidence**: high
- **Evidence**: `__init__` 的 `with self.connect() as conn:` 上执行 `PRAGMA journal_mode = WAL`（持久化到数据库文件，跨连接有效）和 `PRAGMA synchronous = NORMAL`。SQLite 的 `synchronous` 是**每连接**属性，不持久化；`connect()` 每次新建连接只设置 `PRAGMA foreign_keys = ON`，从未设置 `synchronous`，因此所有业务连接（每次采样、每次查询）实际使用默认 `FULL`。意图降低写同步开销的配置实际上没生效（结果更安全但更慢，与代码意图相反）。
- **Failure scenario**: 按 5s 采样写入 WAL 的部署中，每次 `record()` 的 commit 仍做 FULL fsync，采样间隔短或磁盘慢时写延迟高于预期；同时代码读者会误以为已用 NORMAL。
- **Suggested fix**: 在 `connect()` 里与 `foreign_keys` 一并执行 `PRAGMA synchronous = NORMAL`（或明确删掉 `__init__` 里的该语句并在文档说明使用 FULL）。
- **Tests**: 可在 `test_history.py` 中断言 `with store.db.connect() as c: c.execute("PRAGMA synchronous").fetchone()[0] == 1`（NORMAL=1）与刚建库一致，避免配置只作用于一次性连接。

## `scripts/`

### [MEDIUM] `qa_suite.validate_library` 构建完整 Runtime，`--dry-run`/`check.py` 会改写仓库的运行期数据库
- **File**: scripts/qa_suite.py:188-190（及 695-712），scripts/check.py:95
- **Category**: reliability
- **Confidence**: high
- **Evidence**: `validate_library(library, config_dir)` 直接 `runtime = build_runtime(config_dir)`，未传 `settings`，因此会加载 `config/runtime.yaml` 的默认设置：`history.enabled: true`、`scheduler.enabled: true`、`audit.enabled: true`。`build_runtime` 会：构造 `HistoryStore`（`HistoryDatabase.__init__` + `TelemetryStore.__init__` 执行 schema 初始化并立即 `_prune_samples()` 发 `DELETE FROM telemetry_samples`）；构造 `ScheduleStore`（建表并 `heartbeat()` 向 `schedule_owners` 插入一条新的 owner 行）；构造 `SqliteEstopState`（建 `estop_state.db` schema）；构造 `JsonlSink`。`qa_suite.py --dry-run`（文档称「只校验语料，不联网」）在 `main` 里调用 `validate_library` 后直接返回 0，`--list` 同样如此；`check.py` 的 `qa-corpus` 步骤每次都跑 `qa_suite.py --dry-run`，`tests/test_qa_library.py:49,69` 也直接对 `ROOT/config` 调用 `validate_library`。运行时从未调用 `runtime.stop()`。仓库里 `history/history.db`、`schedules/schedules.db`、`schedules/estop_state.db` 均已因此存在。
- **Failure scenario**: 在项目根运行 `scripts/check.py` 或 `qa_suite.py --dry-run` 会写 `history/history.db`（可能删过期采样）、`schedules/schedules.db`（每次新增一个 owner 记录且无清理）、`schedules/estop_state.db`；若此时有 `switchboard serve` 正在跑，会竞争同一 SQLite 写锁（`schedules.db` 的 heartbeat/`history.db` 的 prune），或在测试/CI 机器上产生被 gitignore 的真实运行数据。更严重的是 `--dry-run` 声称的纯校验语义不成立。
- **Suggested fix**: `validate_library` 不需要完整 Runtime：只构建 `DeviceRegistry` + `load_signals` + `load_scenes`（或显式传 `RuntimeSettings(audit=AuditSettings(enabled=False), history=HistorySettings(enabled=False), scheduler=SchedulerSettings(enabled=False), state_refresh=StateRefreshSettings(mode="pull"))`），并且如果确实构造 Runtime，用完也无需启动；最好 `build_runtime` 支持 `validate_only` 或不要在 `validate_library` 里构造历史/调度存储。`qa_suite.run_case` 已经显式用 audit-disabled 的 settings，可复用同样隔离思路。
- **Tests**: 在 `test_qa_library.py` 增加：把临时目录复制一份 config 后删除 `history/`、`schedules/` 子目录，调用 `validate_library(library, tmp_config)`，断言调用后 `tmp_config.parent / "history"` 与 `tmp_config.parent / "schedules"` 均不存在（或 `history.db` 未创建）。

### [LOW] `check.py` 在缺少 `node_modules` 时连纯 Python 的前端构建同步检查一起跳过
- **File**: scripts/check.py:102-127
- **Category**: reliability
- **Confidence**: high
- **Evidence**: `frontend-sync` 步骤被放进 `if npm and (FRONTEND / "node_modules").is_dir():` 分支；但 `frontend_sync_problem()` 只读 `src/switchboard/web/index.html`、`frontend/src` 等文件并比较 mtime，完全不依赖 npm 或 node_modules。
- **Failure scenario**: 干净检出的工作区（未 `npm install`）中，`frontend/src` 已修改但 `src/switchboard/web` 构建产物未重建（或 index.html 引用的 assets 缺失），运行 `scripts/check.py` 输出「[skip] 未找到 npm 或 frontend/node_modules，跳过前端测试与构建同步检查」并「全部通过」；打包/交付的是过期前端。同步检查本可捕获该问题。
- **Suggested fix**: 将 `frontend-sync` 步骤移出 `if npm and node_modules` 分支，始终执行（缺失 node_modules 只跳过 `frontend-test`/`web-build`）。
- **Tests**: 在 `test_review_medium_scripts.py` 增加 `check.main([...])` 或直接检查步骤列表生成逻辑：把 `FRONTEND` 指向无 `node_modules` 的临时目录且 `frontend_sync_problem` 返回非 None 时，`main` 应返回 1 而不是 0。

### [LOW] `sim_device --force --emit-config` 的「像模拟器生成目录」判断可能误删备份配置目录
- **File**: scripts/sim_device.py:264-279
- **Category**: safety
- **Confidence**: medium
- **Evidence**: `_check_emit_target` 在 `--force` 下允许覆盖的目录条件是 `is_empty` 或 `looks_emitted = (target / DEVICES_DIRNAME).is_dir() and (target / "runtime.yaml").is_file()`。任何一份现场配置备份/副本（包含 `devices/` 与 `runtime.yaml`，这是所有配置目录的标准结构）都满足该条件，随后 `emit_config` 执行 `shutil.rmtree(target)` 整目录删除。代码注释声称「只允许覆盖空目录或此前由 sim_device 生成的配置目录」，但目录里没有 sim_device 专属标记。
- **Failure scenario**: 现场工程师把配置备份到 `config_backup/`（里面有 `devices/` 和 `runtime.yaml`），执行 `sim_device.py --config config --emit-config config_backup --force` 期望得到模拟器配置或至少被拒绝；结果 `config_backup/` 被整目录删除，备份丢失。
- **Suggested fix**: `emit_config` 在生成目标目录时写一个标记文件（如 `.sim-generated`，带版本/源路径）；`_check_emit_target` 的 `looks_emitted` 要求该标记存在（兼容旧目录可选再收紧），否则除非目录为空一律拒绝。
- **Tests**: 在 `test_review_medium_scripts.py:75-114` 增加：构造含 `devices/`+`runtime.yaml`+任意用户文件（无标记）的目录，`emit_config(..., force=True)` 必须 `SystemExit` 且文件保留；此前由 `emit_config` 生成的目录（带标记）仍可覆盖。

### [LOW] `field_rehearsal` 在 `--write-every 0` 时仍向 soak 传 `--write-target`，只读浸泡无法通过
- **File**: scripts/field_rehearsal.py:269-292，scripts/soak.py:88-94
- **Category**: api-contract
- **Confidence**: high
- **Evidence**: `field_rehearsal` 构造 soak 命令时无条件 `--write-every str(args.write_every)` 与 `--write-target args.soak_target`；而 `soak.py` 在 `args.write_every > 0` 为假且 `args.write_target` 非空时 `raise SystemExit("--write-target 需要配合大于 0 的 --write-every")`。`field_rehearsal` 的 `--write-every` 默认 2.0，但用户显式传 `0`（想跑只读浸泡）时没有分支。
- **Failure scenario**: `python scripts/field_rehearsal.py --write-every 0`：soak 子进程以非零退出并打印参数错误，`_command_ok("soak")` 为 False，整次演练失败；而 soak 本身支持只读模式。
- **Suggested fix**: 仅当 `args.write_every > 0` 时追加 `--write-every` 与 `--write-target`（或始终传 `--write-every`，值为 0 时不传 `--write-target`）。同时在 `field_rehearsal` 参数解析阶段校验 `--write-every` 必须为非负有限数（soak 侧已校验，但当前演练会先起模拟器再因参数失败）。
- **Tests**: 增加 `field_rehearsal --write-every 0 --skip-soak` 命令构造断言（或离线调用构造命令的辅助函数）确认不出现 `--write-target`；端到端可加一个短时只读演练用例。

### [LOW] `soak` 的审计统计把同一路径下历史轮转分片/既有记录算进本次浸泡，导致误判失败与证据失真
- **File**: scripts/soak.py:55-67, 174-188
- **Category**: reliability
- **Confidence**: medium
- **Evidence**: `_audit_stats` 读取 `path` 以及 `sorted(path.parent.glob(f"{path.stem}-*{path.suffix}"))` 的全部文件，并 `records += len(found)`、`problems.extend(...)`；`audit_files = 1 + len(list(glob(...)))`。若 `--audit-path` 指向一个已有审计记录的目录（例如默认的 `audit/audit.jsonl` 或重复使用的证据路径），之前运行留下的 `audit-*.jsonl` 分片和已有的 `audit.jsonl` 记录都会被统计进来。
- **Failure scenario**: 同一证据目录上次浸泡因崩溃留下一个坏行分片 `soak-audit-20261216-0000.jsonl`；本次浸泡本身干净，但因为 `problems` 非空，`ok=False`，报告写「失败」；或者使用默认 `audit/audit.jsonl` 时 `audit_records` 报告包含生产审计的成千上万条历史记录，作为「本次浸泡审计 X 条」的证据不可信。
- **Suggested fix**: 在浸泡开始前记录当前文件偏移量与分片集合（或开始前清空/使用独立目录），结束时只统计本次新增的记录与新建的分片；`ok` 只针对本次新增内容的坏行。
- **Tests**: 增加 soak 模块级测试：预放一个坏行分片和既有记录，调用 `_audit_stats`（或运行超短 soak）断言不把旧分片算成本次失败；或断言报告只统计本次增量。

### [LOW] `soak` 请求了周期写入但浸泡时长小于首个写入周期时仍判定通过（0 次写入）
- **File**: scripts/soak.py:182-188, 118
- **Category**: reliability
- **Confidence**: medium
- **Evidence**: `ok = (... and not_applied == 0 and (writes == 0 or applied > 0))`。`writes` 只在循环 `now >= next_write` 时递增，`next_write = start + args.write_every`。若 `args.duration < args.write_every`，循环结束前一次写入都不触发，`writes == 0` 使条件恒真，`ok` 为 True。
- **Failure scenario**: `soak.py --duration 1 --write-every 5 --write-target fresh_air_plant.fresh_air_unit_1_enable --json` 返回退出码 0、「通过」，但写入目标一次都没执行；把它当作「周期写入稳定性通过」的证据是错的，尤其 `--poll-interval`/`--duration` 被调小做快速验收时容易遇到。
- **Suggested fix**: 如果 `write_target is not None` 且 `args.write_every > 0`，要求 `writes > 0`（或 `args.duration >= args.write_every` 否则参数错误/明确报告 `write_target_exercised: false` 并使 `ok` 为 False）。
- **Tests**: 增加 soak 参数/逻辑用例：`--duration 0.2 --write-every 10 --write-target ...` 断言 `ok is False` 或退出码非 0，并断言 `writes == 0`。

### [LOW] `hardware_check --device` 只限制读点与急停，不限制 `--write` 目标；写目标设备可不经过前置检查
- **File**: scripts/hardware_check.py:161-180, 212-235
- **Category**: safety
- **Confidence**: medium
- **Evidence**: `device_ids = args.device or runtime.registry.ids()`；读点循环（169-180）只读 `device_ids` 的点，写前置检查（212）只看这些检查项；但写循环（219-235）对 `args.write` 里的任意 `device_id` 直接 `runtime.registry.get(device_id).spec(point)` 并写入，不校验该 `device_id` 是否在 `device_ids` 内。`args.write` 指定另一台设备时，它的连接状态、全部点读质量与期望值核对都不会进入前置检查（`connect` 字典里有全部设备的结果，但只对 `device_ids` 做 check）。
- **Failure scenario**: 现场执行 `hardware_check --config ... --device fresh_air_plant --write chiller_plant.chiller_1_enable=on --estop`：脚本只检查/急停新风机房，却写入了冷冻机房点位；前置检查的「连接/读点/期望值核对存在失败，已跳过全部 --write」保护对写目标设备完全不生效（例如目标设备连接失败或某条件点质量差，其他设备检查全过就照样发写）。
- **Suggested fix**: 在写循环前校验每个 `--write` 的 `device_id in device_ids`（不在则报错/记为失败并阻止写入），或在写之前对该设备补做连接检查与全点读检查后纳入前置失败判定；文档中说明 `--device` 对写入的作用范围。
- **Tests**: 增加用例：`--device fresh_air_plant --write chiller_plant.<point>=...` 应返回失败且 `writes == []`（或不产生写入）；并验证 `--device` 内的正常写入仍可完成。

### [LOW] `hardware_check` 文档/输出说 `warning` 告警「不计入失败」，实际 `verify_mismatch + warning` 会被计入失败
- **File**: scripts/hardware_check.py:243-247, 268, 289-290, 320-325
- **Category**: api-contract
- **Confidence**: high
- **Evidence**: 写入检查项使用 `receipt.ok and receipt.verified is True`；`CommandReceipt.ok` 仅在 `status is ReceiptStatus.APPLIED` 时为 True（models.py:315-317）。而 gateway 在 `device.profile.exclusive_write == False` 且回读不一致时设置 `warning`，同时 `verified=False`、`status=VERIFY_MISMATCH`（gateway.py:862-874, 897-898）。因此这种回执必然让 `check("写入 ...", False)` 进入 `failures`、退出码 1；`_print_text` 却把 warnings 单列并写「告警 N 条（不判失败）」（320-325），`warnings = [receipt for receipt in writes if receipt.get("warning")]` 的条目同时已计入失败。文档字符串（290）也写「警告…不计入失败」。
- **Failure scenario**: 对 `exclusive_write: false` 的设备执行 `hardware_check --write X=...`，现场有另一主站并发写入导致回读不一致：报告同时出现 `[FAIL] 写入 ...`（结果失败 1 项、退出码 1）和「告警 1 条（不判失败）」，现场人员无法判断验收结论；反过来若按输出说明认为告警不影响通过，也与退出码不一致。
- **Suggested fix**: 先定语义：若验收要求回读一致，则把文字改为「告警仅说明原因，验收仍按未验证通过失败」并去掉「不判失败」；若确实希望非独占设备告警不判失败，则检查谓词在 `receipt.warning and receipt.status is ReceiptStatus.VERIFY_MISMATCH` 时放行并单列告警结果。
- **Tests**: 增加临时配置 `exclusive_write: false` 的 `hardware_check` 写入用例，根据选定语义断言退出码/报告字段，确保文本与行为一致。

### [LOW] `qa_suite` 对齐逻辑在模型给 Skill 多传被 pydantic 忽略的字段时把已执行调用当成未执行
- **File**: scripts/qa_suite.py:317-352, 393-410（对照 src/switchboard/agent/loop.py:212 的 `model_validate`）
- **Category**: reliability
- **Confidence**: medium
- **Evidence**: Skill 参数模型都是默认 pydantic v2 `BaseModel`（未设 `extra="forbid"`，见 `skills/builtin/switch.py` 等），模型多给的字段会被忽略并成功执行；`_RecordingSkill.run` 记录的 `args` 是 `args.model_dump()`（无多余字段）。`_align_results` 用 `_args_match(attempt.args, item.args)` 要求尝试记录里的每个 key 都在执行记录里；若 `attempt.args` 多一个被忽略的 key，匹配失败 → `results[index]` 为 `None` → `check_case` 认为「只有尝试记录，没有执行记录（参数校验或工具分派失败）」，而实际上写入已经 applied。
- **Failure scenario**: 模型调用 `set_switch(target="fresh_air_unit_1_enable", on=False, reason="用户要求")`（`reason` 不是 schema 字段但被 pydantic 忽略）：Skill 正常执行且回读 applied，但 `_align_results` 无法把这次 attempt 对到 executed，期望调用 `set_switch` 被判失败并输出误导性的「参数校验或工具分派失败」，用例记 FAIL。同一问题也会让 `unexpected` 检查漏掉该 applied 回执（`results[index]` 是 None）。
- **Suggested fix**: 对齐时用 Skill 的参数模型过滤/规范化 `attempt.args` 后再比较（即 `args_model.model_validate(attempt.args).model_dump()`），或者让 `_align_results` 在精确匹配失败时按工具名顺序做兜底并在已执行参数是尝试参数子集/超集时都视为同一调用。
- **Tests**: 在 `test_review_medium_scripts.py` 的对齐测试里增加：attempt args 含一个 schema 外字段，executed args 为 model_dump 结果，断言 `_align_results` 仍能对齐且 `check_case` 通过。

### [LOW] `qa_suite.run_case` 快照设备状态时忽略读数质量，读失败时可能用影子里的旧值通过状态断言
- **File**: scripts/qa_suite.py:596-599（对照 src/switchboard/gateway.py:247-262）
- **Category**: correctness
- **Confidence**: medium
- **Evidence**: 状态下断言读的是 `reading = await runtime.gateway.read(...)` 后 `state[raw_target] = reading.value`，完全不看 `reading.quality`。而 `gateway.read` 在总线/解码失败时不抛错，返回 `PointReading(value=last.value if last is not None else 默认值, quality=Quality.ERROR, ...)`——即保留上一次影子值。若目标点读失败且旧值恰好等于期望，`state` 断言会通过。
- **Failure scenario**: Mock 传输层在该点读取出错（或某个 Skill/场景把设备状态改到不可读），`gateway.read` 返回 `quality=error` 但 `value` 仍是之前的影子值，恰好等于 `expect.state` 期望 → `check_case` 状态检查通过并记 PASS，即便真实设备状态未被验证。
- **Suggested fix**: 在 `state` 中同时记录 `(value, quality)`，状态断言要求 `quality == "good"`（或在 quality 非 good 时直接追加失败原因）；`validate_library` 可保持不变。
- **Tests**: 增加 `run_case` 级或 `check_case` 级用例：构造 quality=error 的读数（monkeypatch `gateway.read` 返回 `PointReading(quality=Quality.ERROR, value=期望值)`），断言结果失败而不是通过。

### [LOW] `field_rehearsal` 相对 `--config` 的解析基准与子进程 cwd 不一致
- **File**: scripts/field_rehearsal.py:41-48, 180-209
- **Category**: reliability
- **Confidence**: medium
- **Evidence**: 主进程用 `source = Path(args.config)` 相对**当前工作目录**加载设备档案（`load_devices(source / DEVICES_DIRNAME)`，182）并计算 `_expected_words`；而 `_run()` 启动子进程（包括 `sim_device.py --config str(source)`）固定 `cwd=str(ROOT)`，于是 sim_device 解析相对 `"config"` 是相对于 `ROOT` 而不是调用者目录。其余步骤使用绝对路径的临时 `sim_config`，不受影响。
- **Failure scenario**: 在仓库外目录（例如 `C:\tmp`）创建了另一份 `config/`，执行 `python E:\switchboard\scripts\field_rehearsal.py --config config`：主进程读的是 `C:\tmp\config` 的设备档案和初值，但模拟器启动时 `cwd=ROOT` 读的是 `E:\switchboard\config`（另一套点表/初值），于是 `--expect-raw`/`--expect` 的字序与初值核对对不上，演练失败且原因难以定位；若两处设备 id 相同但点位不同还会给出误导性错误。
- **Suggested fix**: 在主进程一开始把 `source = Path(args.config).resolve()`，子进程 `--config` 传绝对路径（临时 `sim_config` 已是绝对/相对 temp 的绝对路径，一并 `resolve()`）；`--out-dir`/`--output` 也明确以调用者 cwd 或 ROOT 为基准之一。
- **Tests**: 增加命令行测试：以 `cwd=tmp_path`（非 ROOT）运行 `field_rehearsal`，传 `--config ROOT/config`（绝对路径）以及临时相对路径副本，断言模拟器读取的是同一份配置/演练通过。
