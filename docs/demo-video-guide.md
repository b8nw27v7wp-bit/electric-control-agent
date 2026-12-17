# switchboard 演示顺序与提示词

## 准备

```powershell
# 重置演示目录
if (Test-Path demo) { Remove-Item -Recurse -Force demo }
New-Item -ItemType Directory -Path demo | Out-Null
Copy-Item -Recurse config demo\config
Remove-Item -Force demo\config\llm.local.yaml -ErrorAction SilentlyContinue

# 固定天气为 mock（28℃ 多云，今天 24~31℃），自动计划改为每分钟触发（便于演示到点执行）
$w = Get-Content demo\config\weather.yaml -Raw
$w = $w -replace 'kind: open_meteo', 'kind: mock'
$w = $w -replace 'when: "0 8 \* \* \*"', 'when: "* * * * *"'
Set-Content demo\config\weather.yaml $w -Encoding UTF8

$env:DEEPSEEK_API_KEY = "你的-key"
.\.venv\Scripts\switchboard.exe serve --config demo\config
```

浏览器打开 `http://127.0.0.1:8080/`。另开一个终端执行下面的 CLI 命令：

```powershell
cd E:\switchboard
chcp 65001
```

## 演示顺序

| 顺序 | 操作 | 对话提示词 / 命令 | 预期结果（截图要点） |
|---|---|---|---|
| 1 | 打开页面，展示总览 | — | 顶栏已连接；对话面板右上角天气徽标显示 `多云 28℃ 24~31℃`；悬停显示地点/体感/湿度/数据时间/来源；点击可刷新 |
| 2 | 对话：自然语言关设备 | `关闭新风机房 1 号新风机组` | 助手说明已关闭并回读确认；右侧设备状态变化；底部审计新增 `applied` 记录 |
| 3 | 对话：模拟量调节 | `把新风机房 1 号电动风阀开到 80%` | 电动风阀开度 60% → 80%，回读一致，审计新增记录 |
| 4 | 对话：批量场景 | `执行门诊日间场景` | 逐条报告场景步骤回读结果，设备状态同步变化 |
| 5 | 对话：越界拒绝 | `把新风机房 1 号电动风阀开到 150%` | 助手解释被量程规则 `R-fresh-air` 拒绝，设备状态不变 |
| 6 | 对话：人工确认 | `把生活热水机房的低区热水泵打开` | 弹出确认对话框；点击确认后写入并回读（点取消则不生效） |
| 7 | 急停：先对话，再点按钮 | `快急停！`，然后点顶栏红色「急停」，最后点「复位」 | 助手说明自己不能急停；点击急停后进入闩锁、普通写入被拒；复位后恢复 |
| 8 | 对话：查询天气 | `现在宁波海曙天气怎么样？` | 返回当前天气、当天高低温、数据时间与来源，与右上角徽标一致 |
| 9 | 查看自动规划任务 | 页面「定时任务」面板（或 `.\.venv\Scripts\switchboard.exe schedule list --config demo\config`） | 面板显示 `每日天气调温` 任务，状态「待批准」、`按天气调温`、`cron * * * * *`、下次执行时间与「批准/取消」按钮；点击「规划天气任务」提示已存在不重复创建 |
| 10 | 预览规划（可选） | `.\.venv\Scripts\switchboard.exe schedule plan --preview --config demo\config` | 显示计划/预计执行时间，不重复创建任务 |
| 11 | 人工批准任务 | 点击面板中任务右侧「批准」并确认（或 `.\.venv\Scripts\switchboard.exe schedule approve <TASK_ID> --by demo --config demo\config`） | toast 显示「已批准定时任务…，下次执行 …」；任务状态变为「已批准」并显示「续期/取消」 |
| 12 | 等待到点执行（≤1 分钟） | 展开任务「执行记录」，或 `schedule list --config demo\config` 和 `audit --config demo\config --tail 12` | 任务执行成功（执行记录显示「成功」与摘要）；页面 1# 新风机组送风温度设定 24℃ → 26℃；审计出现 `schedule_planned` / `schedule_approved` / `schedule_fired` / `schedule_succeeded` |
| 13 | 查看天气配置 | 打开 `demo\config\weather.yaml` | 展示 `display`、`auto_plan`、`rules`（≥30℃ → 26℃）与 `target_signal` |
| 14 | 工程自检（可选收尾） | `.\.venv\Scripts\switchboard.exe selftest --config demo\config` | 输出 9/9 通过 |

## 备用提示词

- 手动创建天气计划：`以后每天早上 8 点根据天气调整新风机房的送风温度`（Agent 调 `create_schedule`，返回任务 id 与「待人工批准」）
- 默认规划预览：`按默认配置帮我预览一下天气调温定时任务`
- 默认规划创建：`创建这个默认天气调温任务`（创建后仍为待人工批准）
