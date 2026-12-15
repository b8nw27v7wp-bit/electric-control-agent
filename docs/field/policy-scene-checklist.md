# 策略与场景现场确认表

> 对应 `docs/advance-plan.md` P0.3。策略是**现场许可**，设备档案是**设备能力**；
> 两者取交集。现场必须逐条确认，不能只依赖 mock 的默认值。

## 1. 策略规则

打开 `config/policy.yaml`，逐条核对：

| 规则 ID | 类型 | 作用 | 现场确认点 | 结果 |
|---|---|---|---|---|
| `R-dim` | range | 调光范围 | 下限/上限是否符合灯具与驱动要求；与档案 `min_value/max_value` 是否一致 | |
| `IL-2` | interlock | 总闸闭合时禁止操作 3-8 号回路 | 条件点是否真的反映总闸；`fail-closed`（读不到按闭合处理）现场是否可接受 | |
| `MI-relay` | min_interval | 继电器变位频率 | 是否不低于继电器机械寿命要求；急停是否必须绕过（当前实现：急停跳过） | |
| `CF-pump` | require_confirm | 水泵回路（`relay_7`）任何来源的启停都要求确认 | 是否所有水泵操作都该人工确认；`risk_at_least: low`（开关也会命中）是否符合现场习惯；确认 token 有效期 `confirm_ttl_s` 是否合适 | |

同时确认文件顶部的全局参数：

| 参数 | 当前值 | 现场值 | 说明 |
|---|---|---|---|
| `confirm_threshold` | `high` | | 达到该风险等级才要求确认 |
| `max_points_per_command` | `12` | | 单次场景/批量最多影响多少点 |
| `confirm_ttl_s` | `120` | | 确认 token 有效期 |

### 验证方法

```powershell
# 量程：越界必须被拒绝，且不产生总线写入
switchboard set relay_board_1 dim_1 150 --config config

# 互锁：先读条件点，再写被禁回路
switchboard read energy_meter main_breaker --config config
switchboard set relay_board_1 relay_3 on --config config

# 频率：同一回路连续两次写入，第二次应被 min_interval 拒绝

# 确认：水泵回路默认要求人工确认
switchboard set relay_board_1 relay_7 on --config config
```

预期：越界 `rule=range`；互锁 `rule=IL-2`（条件点读不到时同样拒绝）；
频率 `rule=min_interval`；水泵 `status=confirm_pending`、`rule=CF-pump`。
每次拒绝/待确认都要能在审计里查到 `rule_id`。跨进程完成确认需要设置
`SWITCHBOARD_CONFIRM_SECRET`。

## 2. 场景清单

打开 `config/scenes.yaml`，逐条确认：

| 场景 | 步骤（信号 → 目标） | 现场允许？ | 预期结果 | 结果 |
|---|---|---|---|---|
| `outpatient_day` 门诊日间 | 送风机 on、可调送风投入、新风阀 80%、送风量 80% | | 全部 applied 或如实报告被拒步骤 | |
| `night_saving` 夜间节能 | 可调送风停止、新风阀 30%、送风量 30% | | 同上 | |
| `full_ventilation` 全面换气 | 送风机 on、可调送风投入、新风阀 100%、送风量 100% | | 同上 | |

确认要点：

- 每个场景用到的信号都在 `config/signals.yaml` 白名单里。
- 场景是**尽力而为**：被策略拒绝的步骤跳过，其余照做，摘要如实报告。
- 现场第一次执行场景前，先做只读核对；执行后逐点回读确认状态。

```powershell
# CLI 触发场景（也可以从 Web 页面点按钮；需要真实厂商 key）
switchboard chat --config config
# 输入：门诊日间
```

## 3. 安全测试点

| 项目 | 选择 | 确认人 |
|---|---|---|
| 允许现场写入的安全点 | 建议备用回路 `relay_8`（`spare_circuit`） | |
| 可接受的急停影响范围 | | |
| 现场配合人 / 断电方式 | | |

## 4. 签核

| 项目 | 记录人 | 日期 | 结论 |
|---|---|---|---|
| 策略规则确认 | | | |
| 场景清单确认 | | | |
| 安全测试点确认 | | | |
