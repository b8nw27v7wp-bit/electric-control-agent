# 策略规格

策略引擎是纯函数：`(command, shadow_snapshot) → PolicyDecision`。
不产生副作用，不起 IO，可回放、可单测。

## 判定顺序

短路求值，命中即停：

```
1. 静态拒绝    点不存在 / 不可写 / 值类型不符
2. 量程        超出 min_value / max_value
3. 设备状态    设备离线或影子状态 error
4. 互锁        任何 InterlockRule 的 when 条件满足
5. 频率        距上次同点写入 < min_interval
6. 并发        单次操作影响点数 > max_points_per_command
7. 确认        风险等级 >= confirm_threshold，或命中 RequireConfirmRule
8. 放行
```

前六条命中返回 `deny`，第七条命中返回 `confirm`，其余 `allow`。
**急停命令**在量程检查之后直接放行（跳过 3–7 条），见下文「紧急路径」。

**为什么确认排在频率之后**：如果操作本身就违反硬件保护，弹确认框毫无意义——
用户只能点"取消"。先拒绝脏的，再问该问的。

## PolicyDecision

```python
class PolicyDecision(BaseModel):
    verdict: Literal["allow", "deny", "confirm"]
    rule_id: str | None      # 命中的规则 id，进审计
    reason: str              # 人类可读，会进 tool_result 给模型
    confirm_token: str | None  # verdict == "confirm" 时签发
```

`reason` 同时服务于两个读者：模型（据此调整行为或向用户解释）和运维（查事故）。
所以它要写具体：

- ✅ `"IL-2: 总闸闭合时禁止操作 3-8 号回路（当前 main_breaker=true）"`
- ❌ `"策略拒绝"`

## 规则类型

### RangeRule

```yaml
- id: R-dimmer-1
  type: range
  device: relay_board_1
  points: [dim_1, dim_2]
  min: 0
  max: 100
```

也可以直接在设备档案里写 `min_value` / `max_value`。
两处都写时取交集。

### InterlockRule

互锁是电控里最重要的规则类型。表达"当 A 处于某状态时，禁止操作 B"。

```yaml
- id: IL-2
  type: interlock
  when:
    device: energy_meter
    point: main_breaker
    equals: true
  deny:
    device: relay_board_1
    points: [relay_3, relay_4, relay_5, relay_6, relay_7, relay_8]
  reason: 总闸闭合时禁止操作大功率回路
```

`when` 支持三种形式：

| 形式 | 含义 |
|---|---|
| `equals: <值>` | 精确匹配 |
| `above: <数>` / `below: <数>` | 数值比较 |
| `in: [<值>, ...]` | 枚举匹配 |

`when` 引用的点在影子状态里是 `stale` 或 `error` 时，**互锁按"条件成立"处理**（fail-closed）。
这是刻意保守：读不到总闸状态，就不能假设它是安全的。

### MinIntervalRule

```yaml
- id: MI-relay
  type: min_interval
  device: relay_board_1
  points: [relay_1, relay_2, relay_3]
  seconds: 0.5
```

通常直接写在设备档案的 `min_interval` 里。策略层再写一遍是为了覆盖
"某几个点组合起来限制更严"的场景。

### RequireConfirmRule

```yaml
- id: CF-high-power
  type: require_confirm
  risk_at_least: HIGH
  reason: 高风险操作需要二次确认
```

确认流程：

```
write(cmd) → decision.verdict == "confirm", token = <sig>
           → receipt.status == "confirm_pending"
调用方带着 token 重放同一条件 → gateway.confirm(command, token) → 再次判定 → allow
```

token 绑定的内容：`device_id + point + value`。
任一变化则 token 失效。默认有效期 120 秒。**单次使用**：复核通过后、执行前标记已用，
重放同一 token 返回 rejected（`rule_id=confirm_token`）。先标记再执行，是为了让
执行失败也不留下可重放的 token。

## 紧急路径

`CommandGateway.emergency_stop()` 跳过的规则：**设备状态、互锁、频率、确认**。
仍然执行的规则：**静态、量程**。

为什么保留量程：急停写的是"断开"，越界的值不可能是合法的断开命令。
为什么跳过互锁：互锁的意义是防误操作，急停本身就是为了打破正常操作序列。
为什么跳过设备状态：急停存在的意义就是"现在就要断"。总线读失败导致影子状态
为 `error` 时仍应尽力下发，由执行层如实返回 `failed`，而不是连尝试都不做。
急停覆盖**全部可写输出**：开关位点写 `false`，模拟量写 `emergency_value`
（未配置时取 `min_value`，再退回 0）；档案里 `emergency_stop: false` 的点不参与。

## 审计

每条命令（无论放行还是拒绝）都写一条记录：

```json
{
  "ts": "2026-12-03T14:52:11.203+08:00",
  "command_id": "cmd_01HX...",
  "actor": "agent:session-7f2a",
  "device": "relay_board_1",
  "point": "relay_3",
  "requested": false,
  "prev": true,
  "final": false,
  "verified": true,
  "verdict": "allow",
  "rule_id": null,
  "reason": "用户要求关闭三号回路照明",
  "decision_reason": "",
  "transport": "modbus_tcp 192.168.1.50:502 unit=1",
  "warning": ""
}
```

`reason` 是操作发起原因（`command.reason`）；`decision_reason` 是命中规则当时给出的
解释（`decision.reason`），拒绝与要求确认时非空。旧版本落盘的 JSONL 没有这个字段，
读取时按空串处理，不影响历史文件。

拒绝的记录 `final` 与 `prev` 相同（没发生写入），但 `verdict` 与 `rule_id` 有值。
这样"谁在什么时候试图做什么被拦下来了"是可查的。

`warning` 是非致命告警，默认为空串。例如设备档案标记 `exclusive_write: false` 时，
回读不一致仍记录为 `verify_mismatch`，但 `warning` 会写明另一主站可能并发写入。
**warning 是告警，不改变回读不一致的 `verify_mismatch` 状态，也不参与规则判定。**

## 已定事项

1. **策略热更新**：已定——v1 启动时装载，改 `policy.yaml` 需重启；
   SIGHUP / 文件监听列入 v2 backlog（`harness-plan.md` D7）。
2. **规则的优先级**：已定——所有规则平级、命中即短路；
   暂不引入"allow 覆盖 deny"，出现真实需求时再加优先级。
3. **跨设备原子性**：已定——尽力而为 + 如实报告部分成功，不回滚；
   场景 strict 模式列入 v2 backlog（`harness-plan.md` D5）。
