# 运维手册

> 适用：v1 部署与日常运维。现场接入步骤见 [`p1-runbook.md`](p1-runbook.md)，
> 验收记录模板见 [`acceptance-record-template.md`](acceptance-record-template.md)。

## 1. 安装与升级

```powershell
# 核心（Mock / 配置解析 / CLI）
pip install switchboard-0.1.0-py3-none-any.whl

# 现场需要的 extras（从索引安装同版本；离线环境先准备 wheelhouse）
pip install "switchboard[modbus,http,llm,llm-openai]==0.1.0"
```

| extra | 用途 |
|---|---|
| `modbus` | pymodbus + pyserial（TCP/RTU 现场） |
| `http` | FastAPI + uvicorn（Web 与 `/api/estop`） |
| `llm` / `llm-openai` | Anthropic / OpenAI 兼容模型 |
| `dev` | pytest / ruff / mypy |

升级：停服务 → 备份 `config/` 与 `audit/` → 安装新 wheel → `switchboard selftest` →
启动。回滚见 §7。

### 前端源码与重新构建

wheel 已包含 Vue 构建产物，部署机不需要 Node.js。只有修改 `frontend/` 后才需要：

```powershell
cd frontend
npm ci
npm run test
npm run build
```

`npm run build` 先执行 TypeScript/Vue 类型检查，再把带哈希的 JS/CSS 写入
`src/switchboard/web/`；随后构建 wheel 时会一并打包。打 wheel 前删除仓库根的
`build/`，否则 setuptools 的 `build/lib` 缓存会把上一次的哈希资源一起带进包。
不要用开发服务器替代生产交付，生产页面仍由 FastAPI 的 `/` 与 `/static/` 同源托管。

### 模型密钥与设置界面

密钥三种来源，优先级从高到低：

1. **环境变量**（部署机推荐）：`llm.yaml` 里 `api_key_env` 指向的变量，如 `DEEPSEEK_API_KEY`。
   设置界面只显示「环境变量」，本地值不生效。
2. **系统凭据库**：页面「设置」里填的 key。Windows 凭据管理器里条目为 service=`switchboard`、
   account=`llm:<provider>`；`cmdkey /list | findstr switchboard` 能看到条目（不含密码）。
   macOS/Linux 分别落钥匙串与 SecretService。
3. **本地文件**（降级）：没装 `keyring` 时才写 `config/llm.local.yaml` 的 `api_key`，明文且已 gitignore。

装了 `keyring` 但 key 仍在文件里时，重启 `switchboard serve`：启动会把明文迁进凭据库并删除文件里的明文
（日志会提示迁移了哪些 provider）。界面「清除已存密钥」删除凭据库条目；删除 provider 也会一并清理。

排查顺序：先点「测试连接」，它给出发往 `base_url` 的最小请求结果（成功含耗时与 tools 是否被接受）；
再确认 `model` 名与网关实际支持的模型一致；最后才怀疑网络/代理。
接口错误只带状态码与响应片段，不含密钥，可以整段贴出来排查。

## 2. 配置目录

```
config/
├── devices/*.yaml     # 设备档案（地址、类型、缩放、字序、传输层）
├── signals.yaml       # 信号白名单：模型说的名字 → 设备/点
├── policy.yaml        # 量程 / 互锁 / 频率 / 确认
├── scenes.yaml        # 场景
├── llm.yaml           # 模型提供方（key 只从环境变量读）
└── runtime.yaml       # 刷新模式、审计、Web 监听
```

设备档案、信号表、场景与 `runtime.yaml` 的修改仍需重启进程。只有 `policy.yaml`
可以在运行中的 `serve` 进程里热更新（见 §3.1）；重载失败时旧策略继续生效。

## 3. 启动与停止

```powershell
# 查看配置解析出的设备与点
switchboard devices --config config

# 离线自检（mock，不接硬件）
switchboard selftest --config config

# Web 界面
switchboard serve --config config
# 默认 http://127.0.0.1:8080/
```

| 检查 | 命令 / 地址 |
|---|---|
| 健康 | `GET /api/health`（`ok=true`、审计未降级、当前策略摘要） |
| 状态 | `GET /api/state`（每点 `quality`、`read_at`） |
| 实时推送 | `GET /api/events`（SSE：`snapshot`/`state`，15s 心跳） |
| 只读点表 | `GET /api/devices`（address/dtype/scale/量程/字序/独占写） |
| 急停 | `POST /api/estop` 或 `switchboard stop` |
| 审计 | `GET /api/audit` 或 `switchboard audit --file ...` |
| 策略热更新 | `POST /api/policy/reload`（见 §3.1） |

停止：Ctrl+C 或终止进程。`Runtime.stop()` 会停止 poller、排空审计队列、关闭串口/TCP。

### 二次确认（CLI）

CLI 写入默认 `risk=low`；要触发策略里的确认规则，显式提高风险等级：

```powershell
# 两端必须使用同一个密钥，token 才能跨进程校验
$env:SWITCHBOARD_CONFIRM_SECRET = "现场约定的长随机串"

switchboard set relay_board_1 relay_3 on --risk high
# → 待确认，打印 token
switchboard set relay_board_1 relay_3 on --confirm <token>
```

未设置 `SWITCHBOARD_CONFIRM_SECRET` 时，token 只在本进程内有效，
CLI 会直接提示，而不是打印一条必然失败的重跑命令。

### 3.1 策略热更新（运行中的 serve）

不要直接改运行进程里的内存；按下面三步走：

```powershell
# 1) 先离线校验：设备/点引用、规则 id、量程都合法才继续
switchboard policy check --config config

# 2) 用运行中的服务重新装载 policy.yaml
#    配了 token 时带上 Authorization
$headers = @{ Authorization = "Bearer $env:SWITCHBOARD_TOKEN" }
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8080/api/policy/reload" -Headers $headers

# 3) 确认生效：rules/rule_ids 与 policy.yaml 一致
Invoke-RestMethod -Uri "http://127.0.0.1:8080/api/health"
```

- 合法配置：立即生效，`GET /api/health` 的 `policy.rules` / `rule_ids` 更新。
- 坏 YAML、非法 UTF-8、引用了不存在的设备/点，或重载后规则为空（例如
  `policy.yaml` 被误删）：接口返回 400，**旧策略继续生效**，服务不会进入半配置
  状态。确实要从 N 条规则清空到 0 条，请改文件后重启进程，不要在运行中热更新。
- 重载不更换确认 token 签名密钥；但 `confirm()` 会按新策略复核——如果重载后
  新增了确认规则，旧 token 会返回 `rejected`，需要重新发起操作。
- 重载成功写一条 `kind=event` / `event=policy_reload` 的 JSONL 审计记录
  （含规则数与 rule_ids）；失败写 `policy_reload_failed`（含错误文本），
  旧策略继续生效。事件行与命令行在同一个审计文件里，按 `kind` 区分。

### 3.2 写前预演（不碰硬件）

现场改接线/策略前，先确认目标点会被哪条规则拦住：

```powershell
switchboard set relay_board_1 dim_1 60 --dry-run
# 预演（未写入）：relay_board_1.dim_1 → 60
#   判定：allow  rule=-
# 退出码：allow=0，deny/confirm=1
```

预演只刷新互锁条件点（读总线）并做策略判定，不写硬件、不写审计、
不消耗确认 token。

### 3.3 离线 TCP 现场演练（接真机前）

没有硬件时，用模拟器把 P1/P2 的命令路径跑一遍：

```powershell
# 一条命令：起真实 Modbus TCP 从站 + 字序核对 + 写入/回读/急停 + soak
python scripts/field_rehearsal.py --config config --soak-duration 120

# 也可以手工起模拟器，再用临时配置操作
python scripts/sim_device.py --config config --port 15020 --emit-config .tmp/field-sim
switchboard --config .tmp/field-sim read energy_meter power_total --raw
python scripts/hardware_check.py --config .tmp/field-sim --expect-raw energy_meter.power_total=0x404C,0xCCCD --write relay_board_1.relay_8=on --estop
```

故障注入：`--fail-writes` 让写入"成功"但回读不变（`verify_mismatch`）；
`--exception-code 2` 让从站回异常码。证据写到
`docs/field/evidence/tcp-rehearsal.json` 与同名 `.md`。

**边界**：这是离线演练，不能替代 M6.3–M6.6 的真机、真实串口、8h、PLC 并发与
物理急停验收；报告首行会标注离线性质。

## 4. 审计

- 默认路径：`audit/audit.jsonl`，按大小轮转（`runtime.yaml` 的 `rotate_mb`，默认 32MB），
  保留 `keep` 个文件（默认 10）。
- 查询历史：

```powershell
switchboard audit --file audit/audit.jsonl --tail 20
switchboard audit --file audit/audit.jsonl --since 2026-12-08T00:00:00Z --json
switchboard audit --file audit/audit.jsonl --export audit/export.jsonl
```

- 审计行分两类：`kind=command` 是写操作/判定，`kind=event` 是系统事件
  （如 `policy_reload`）；事件行 `status=event`，`device`/`point` 为空，
  结构化信息在 `event_data`。旧文件没有 `kind` 字段，按 command 记录读取。
- 轮转文件 `audit-*.jsonl` 可分别用 `--file` 查询。
- 回执 `audit_ok=false` 或日志「审计降级」：检查目录权限、磁盘空间；
  已经发生的硬件动作不会回滚。writer 会按退避（0.5s → 10s）自动重试，
  磁盘/权限恢复后 `degraded` 自动清除并补写队列中的记录，不需要重启进程。

## 5. 安全

- `server.bind` 默认 `127.0.0.1`；改成非回环地址时必须设置
  `SWITCHBOARD_TOKEN`（`server.token_env`），否则拒绝启动。
  鉴权按**实际**监听地址判定（`serve --host` 也算）。页面不提供 token 输入框
  （个人本机场景不需要）：所有 `/api/*` 请求仍会带 `Authorization: Bearer …`，
  值取自浏览器 localStorage 的 `switchboard.token`。需要时在浏览器控制台预置一次：

  ```js
  localStorage.setItem('switchboard.token', '<token>')
  ```

  或者由反向代理注入请求头，页面本身不负责存放凭据。
- 确认 token 的跨进程密钥是 `SWITCHBOARD_CONFIRM_SECRET`；不设置则每个进程随机。
  密钥只放环境变量，不要写进配置文件或仓库。
- 所有写入必须经过 `CommandGateway`：策略 → 下发 → 回读 → 审计。
  不要为“快”关闭 `verify_readback`。
- 急停三条路径：物理按钮、`switchboard stop`、`POST /api/estop`；
  都不经过模型、不排在普通写入批次之后、不要求确认。急停覆盖全部可写输出：开关断开，
  模拟量写档案的 `emergency_value`（默认 `min_value`/0）；
  `emergency_stop: false` 的点不参与。启用调度时急停闩锁与代次持久化在
  `schedules/estop_state.db`，各进程共享；复位统一走页面/`POST /api/resume`
  （记 `estop_reset` 审计），复位后已批准的定时任务需要重新批准。
- 信号白名单（`signals.yaml`）是模型能力的边界；不要给模型开放未确认的点。

## 6. 常见故障

| 现象 | 优先检查 |
|---|---|
| `连接失败` / `TransportUnavailable` | 网线/串口、IP/端口、`unit_id`、串口是否被占用 |
| 读 `quality=error` | 连接、地址、从站异常码；看审计与 `/api/state` |
| `verify_mismatch` | 设备是否执行、是否多主站；`exclusive_write` 设置 |
| `warning`（非独占） | PLC 并发写；只告警，不判故障；记录现场现象 |
| 审计降级 | 目录权限、磁盘空间；回执 `audit_ok=false` |
| 缺 pyserial | `pip install "switchboard[modbus]"` |
| 确认 token 无效/已过期 | token 单次、单点、120s；值或点变了要重新发起；跨进程要同一 `SWITCHBOARD_CONFIRM_SECRET` |
| 模型调用失败 | `llm.yaml` 的 provider、环境变量 key、网络；失败会作为 `is_error` 回灌 |
| 服务启动被拒 | 非回环 bind 但未设置 token |

## 7. 备份、回滚与归档

1. 备份 `config/`、`audit/` 与当前 wheel/tag。
2. 回滚配置：恢复备份，或把设备 `transport.kind` 改回 `mock`。
3. 回滚版本：停止服务 → 安装上一个 wheel → `selftest` → 启动。
4. 保留现场 `hardware_check --json` 报告与审计文件，不要覆盖。
5. 交付归档：

```powershell
python scripts/archive_release.py --include-audit
```

归档包含配置、文档、审计样例、构建产物与带 SHA256 的 `manifest.json`；
`config/*.local.yaml`（含 `llm.local.yaml`）与 `.env*` 不进入归档。

## 8. 交付检查

- [ ] `scripts/check.py --full` 全绿
- [ ] `switchboard selftest` 9/9
- [ ] `switchboard devices` 与现场点表一致；`GET /api/devices` 与档案一致
- [ ] `switchboard policy check` 通过
- [ ] `hardware_check --expect-raw` 全部 PASS
- [ ] 审计可查、可导出，抽查 10 条对得上
- [ ] 三条急停路径验证（物理按钮由现场确认）
- [ ] 验收记录按模板签字
