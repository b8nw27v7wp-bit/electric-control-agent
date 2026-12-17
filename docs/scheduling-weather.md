# 定时任务与天气调温

这套能力把「Agent 发布定时任务」和「读取宁波市海曙区天气设定温度」落到现有网关框架上，不新增硬件写旁路。

## 组成

| 模块 | 作用 |
|---|---|
| `config/weather.yaml` | 地点（宁波市海曙区）、天气提供方、缓存/新鲜度、目标信号、确定性调温规则、展示与自动任务规划模板 |
| `weather/` | Open-Meteo / Mock 天气适配器、缓存、规则计算 `compute_target_c()` |
| `skills/builtin/temperature.py` | `set_temperature`、`get_weather`、`apply_weather_setpoint` |
| `scheduling/` | 5 字段 cron、SQLite 任务库、到点执行器 `SchedulerRunner`、天气自动规划 `planner.py` |
| `skills/builtin/schedule.py` | `create_schedule`、`list_schedules`、`cancel_schedule`、`plan_weather_schedule` |
| 网关任务授权 | `WriteGrant` + 服务端授权查询器：批准后仅跳过确认环节 |
| HTTP / CLI / Web | `/api/weather`、`/api/schedules*`、`POST /api/schedules/plan`、`switchboard schedule list/approve/cancel/plan`、Web 定时任务面板（`SchedulePanel`） |

## 温度设定点

天气调温默认写入 `fresh_air_plant.fresh_air_unit_1_temp_setpoint`（信号 `fresh_air_unit_1_temp_setpoint`）；`weather.yaml` 的 `target_signals` 可列出多台空调的送风温度设定点（必须包含 `target_signal`，留空时只写 `target_signal`）。默认配置覆盖：

- `fresh_air_unit_1_temp_setpoint`、`fresh_air_unit_2_temp_setpoint`
- `ahu_1_temp_setpoint`、`ahu_2_temp_setpoint`

`apply_weather_setpoint` 先把目标信号全部静态校验一遍，再经 `write_many` 批量下发；每台单独按死区判断，已满足的跳过，其余写入并回读。

- Modbus 保持寄存器、`uint16`、`scale: 0.1`、单位 `°C`；
- 档案量程与策略 `R-fresh-temp` 均限制在 `18..28°C`；
- `emergency_stop: false`：它是调节设定值，不是执行机构输出；急停仍会断开设备启停点；
- 地址与初值是演示点表，现场以 PLC 点表为准修改 `config/devices/fresh_air_plant.yaml`。

## 天气与规则

- 默认提供方 `open_meteo`，按宁波市海曙区坐标（约 `29.859, 121.551`）查询当前天气与当天最高/最低温；不需要 API key，需要 `httpx`（`pip install -e ".[weather]"`）。
- `provider.kind: mock` 使用 `mock` 段的固定数值，适合离线演示与测试。
- 规则表按 `metric`（默认当天预报最高温 `today_max_c`）从高到低匹配，结果再夹到 `min_target_c..max_target_c`。示例：≥30℃ → 26℃；≥10℃ → 24℃；其余 → 22℃。
- 缓存 10 分钟；取数失败时仅在 `max_age_s`（默认 6 小时）内且仍属于当地当天的缓存可兜底；否则 `WeatherError`，**不写设备**。
- 当前设定值与目标差值小于 `deadband_c` 时跳过写入（多台目标时逐台判断）。
- 天气只解析数值与时间，不把上游文本送入模型上下文。

## 展示与自动任务规划

`config/weather.yaml` 另有：

```yaml
display:
  show: true        # 对话框右上角天气徽标
  refresh_s: 600    # 前端轮询 /api/weather 的周期（30..3600 秒）
auto_plan:
  enabled: true
  name: 每日天气调温
  when: "0 8 * * *" # 必须是 5 字段 cron
  catch_up_grace_min: 30
  expires_days: 30
```

- `GET /api/weather`：只读返回 `enabled/available/weather/error/display`。天气上游失败
  仍返回 200 与 `available=false`（不 500，不编造温度）；每条读数带 `fetched_at`、
  `source`、`cached`。
- 前端 `useWeather()` 按 `display.refresh_s` 轮询，App 卸载时 `stop()` 并使在途响应失效；
  对话框（`ChatPanel`）头部右上角显示天气图标、状况、当前气温与当天高低温，悬停显示
  地点/体感/湿度/数据时间/来源，点击可立即刷新。`display.show: false` 或未配置天气时不显示。
- 自动任务规划（`scheduling/planner.py`）按 `auto_plan` 生成一条
  `apply_weather_setpoint` 任务：
  - `runtime.yaml` 的 `scheduler.auto_plan_weather: true` 且 `auto_plan.enabled: true`
    时，`switchboard serve` 启动即幂等规划（已存在活动任务不重复创建）；
  - `POST /api/schedules/plan`、`switchboard schedule plan [--preview] [--json]` 与
    Agent 工具 `plan_weather_schedule(create=...)` 可主动预览/创建；
  - 计划任务始终是 `pending_approval`，**绝不自动批准**；同名任务被人工取消
    （`revoked`）后不自动重建；`expired` 时才允许重新规划；
  - 创建成功记 `schedule_planned` 审计事件；到点执行仍走策略、互锁、回读与审计。
- Web 定时任务面板（`SchedulePanel` + `useSchedules()`）位于对话面板与审计面板之间：
  - 5s 轮询 `GET /api/schedules`，展示任务名、批准状态、Skill 与参数、cron/单次计划、时区、
    下次执行、最近执行结果、批准人、授权到期与任务到期时间；
  - 每个任务可展开执行记录（按需读取 `GET /api/schedules/{id}/runs?limit=50`），面板底部折叠展示
    跨任务最近执行记录（`recent_runs`）；
  - 操作按钮：批准 / 续期 / 重新批准（确认框，默认 `approved_by: "web"`）、取消（确认框）与
    「规划天气任务」（`POST /api/schedules/plan`）；失败时以 toast 显示服务端原因
    （如急停闩锁下批准返回 409）；
  - 急停闩锁生效时禁用批准按钮并给出提示；调度器未运行时在面板头部和正文提示到点不会执行；
    定时任务未启用时显示空状态且不提供规划入口；因坏 cron/时区等被停用的任务额外显示
    「已停用」标记，需重新批准的任务不展示已失效的旧批准人/授权到期信息；
  - 面板只调用现有 HTTP 接口，不新增写路径，也不自动批准任何任务。

## Agent 工具

| 工具 | 说明 |
|---|---|
| `get_weather` | 读取海曙天气，返回温度、湿度、当天高低温、数据时间与来源；只读 |
| `set_temperature(target, temperature_c)` | 把温度设定点写成指定摄氏度；仅接受可写、单位为℃的信号 |
| `apply_weather_setpoint` | 读取天气 → 规则计算 → 检查死区 → 经网关写设定点；失败/越界不写 |
| `create_schedule` | 创建**待人工批准**的定时任务，支持 `apply_weather_setpoint` / `set_temperature` / `set_switch` / `set_level` / `set_scene` |
| `plan_weather_schedule` | 按 `weather.yaml` 的 `auto_plan` 预览或创建待批准天气调温任务（幂等，不自动批准） |
| `list_schedules` | 查看计划、下次执行时间、批准状态和最近结果 |
| `cancel_schedule` | 取消任务并作废授权；需用户同意后带 `confirm=true`（未确认会被拒绝） |

Agent 工具会看到注入的当前时间（`Asia/Shanghai`）。系统提示明确要求：`create_schedule` 成功只代表待批准，不能声称已经生效。

## 无人值守授权

1. Agent 创建任务 → 状态 `pending_approval`，调度器不执行。
2. 人工批准（调用 `POST /api/schedules/{id}/approve`，或 CLI `switchboard schedule approve ID`）：
   - 记录当前确认策略指纹 `confirm_policy_fingerprint()`；
   - 记录任务库中共享的当前急停代次（跨进程一致，不受调用方进程内存影响）；
   - 校验任务未取消/未过期（授权到期或 `needs_reapproval` 可重新批准，已取消任务拒绝），计算下一次执行时间；
   - 授权有效期取 `approval_expires_at` 与任务 `expires_at` 较早者（默认 30 天）。
3. 到点执行：
   - 调度器用保存的 Skill 参数执行，不调用 LLM，`actor = scheduler:<task_id>`；
   - 通过 `SkillContext.write()` 透传服务端 `grant_id`，最终仍走 `CommandGateway.write_many()`；
   - 网关核验授权查询器返回的授权未被撤销/过期（含共享急停代次）、确认策略指纹一致后，只跳过确认环节重新判定；
   - 量程、互锁、设备状态、最小写入间隔、急停闩锁、写后回读、审计全部照常。
4. 任一下列情况授权失效，任务停在 `needs_reapproval` 或 `expired`，不写设备：
   - 确认阈值或任意 `require_confirm` 规则变化（策略热更新）；
   - 发生急停（共享急停代次推进，所有已批准任务立即失效；复位后必须人工重新批准，重新批准后可按新代次正常执行）；
   - 任务被取消、任务/授权到期；
   - 策略新增了原本未包含的确认要求（指纹变化）。
5. Agent 无法批准任务，也没有工具能设置 `grant_id`；`grant_id` 只由服务端 `SchedulerRunner` 注入。

## 调度与可靠性

- 调度器只在 `switchboard serve` 运行时启动；部署时应把 `serve` 注册为后台服务（Windows 服务/开机启动项），否则到点不会执行。
- 支持 5 字段 cron（分 时 日 月 周，`*`、列表、范围、步长，周字段 0/7 为周日）与单次 ISO 8601 时间；全部按 `runtime.yaml` 的 `scheduler.timezone`（默认 `Asia/Shanghai`）计算。夏令时跳变按绝对时间处理（重复时刻只执行一次、不存在的本地时刻跳过），闰日任务按日历搜索。
- 任务与执行记录落 SQLite（默认 `schedules/schedules.db`，相对项目根、已 gitignore）；急停闩锁与代次在启用调度时共享持久化于同目录 `estop_state.db`，`serve`/CLI 各进程一致。
- 到点前先原子领取并推进 `next_run_at`，多进程/重启不重复执行同一计划时刻；执行中标记 `running_since` 与实例 owner/心跳，其他实例不抢占仍存活的运行；上一次未结束时本次记为 `skipped` 并推进下次。
- 服务停机错过时刻：宽限期内（默认 30 分钟，可逐任务设置）补跑一次；超过宽限期记 `missed` 并推进到下一次；单次任务标记错过并停用。
- 启动时只回收本实例、遗留或失联（心跳超时/本机进程已退出）的 `running` 记失败并清占位，**不重放**可能已经发出的写入。
- 急停期间调度器不启动任何任务；任意入口触发急停（Web/CLI/Skill）都会推进共享代次并作废已批准授权，复位后需人工重新批准。

## 配置

`config/runtime.yaml`：

```yaml
scheduler:
  enabled: true
  path: schedules/schedules.db
  timezone: Asia/Shanghai
  poll_interval_s: 5.0
  default_catch_up_grace_s: 1800
  approval_ttl_days: 30
  # 启动时按 weather.yaml 的 auto_plan 规划一条待批准的天气调温任务
  auto_plan_weather: true
```

## 接口与运维

- `GET /api/weather`：天气快照与展示配置（只读，上游失败为 200 + `available=false`）。
- `GET /api/schedules`：任务、批准/执行状态、最近执行记录。
- `GET /api/schedules/{id}/runs`：某任务的执行历史。
- `POST /api/schedules/plan`：按 `auto_plan` 幂等创建待批准天气调温任务（不批准）。
- `POST /api/schedules/{id}/approve`：人工批准，请求体可带 `{"approved_by": "..."}`。
- `DELETE /api/schedules/{id}`：取消任务并作废授权。
- `switchboard schedule list [--json]`、`switchboard schedule approve ID [--by NAME]`、`switchboard schedule cancel ID`、`switchboard schedule plan [--preview] [--json]`。

示例对话：

> 用户：每天早上 8 点根据天气把新风机房送风温度调一下
> Agent：调用 `create_schedule(skill="apply_weather_setpoint", when="0 8 * * *", ...)`，返回任务 id 并说明「待人工批准」
> 运维：`switchboard schedule approve <id>`（或调用 `POST /api/schedules/<id>/approve`）
> 到点：`serve` 内调度器读取海曙天气 → 规则算出目标温度 → 网关写入并回读 → 记录 `schedule_*` 审计事件
