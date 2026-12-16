# 架构

## 1. 为什么是这个形状

电控场景和聊天机器人的根本差别：**错误有物理后果，且不可撤销**。
一次错误的寄存器写入可能烧掉设备、打断产线、或让某个回路在无人状态下带电。

由此推出三个结构性约束，它们解释了所有分层：

- 模型的输出不可信 → 模型只能表达**意图**（调用 Skill），不能表达**动作**（写地址）。
- 意图到动作的翻译必须可审计 → 中间必须有显式的 `DeviceCommand` 对象。
- 动作的执行必须可拦截 → 所有写操作汇聚到单一闸口 `CommandGateway`。

## 2. 分层职责

### transport/ — 字节层

只认 `(kind, address, count) → list[int]`。不知道"3 号回路"是什么，也不知道单位。
这一层唯一的职责是：把 16 位寄存器的读写做对，处理好连接、超时、重连、异常码。

这一层**不应该**知道缩放、量程、业务语义。换协议（Modbus → OPC UA）只动这里。

### devices/ — 工程值层

设备档案（YAML）把寄存器字映射成有物理意义的点：

```yaml
relay_3:  { kind: coil, address: 2, dtype: bool }
power_kw: { kind: holding_register, address: 100, dtype: uint32, scale: 0.001, unit: kW }
```

编解码规则：
- `raw → value`：按 `dtype` 与档案级 `word_order` 解释字序 → 应用 `scale` / `offset` → 附加 `unit`。
  `word_order: big|little` 只影响 32 位类型的高低字排列，寄存器内部字节序始终为 big-endian。
- `value → raw`：反解，并在**编码前**做量程检查（不要等硬件拒绝）。

### state/ — 影子状态

每个点保存最近一次成功读数的 `(value, read_at, quality)`。
`update()` 只在值或质量变化时通知监听器；`ShadowBroadcaster` 把变更复制到
有界队列，供 `GET /api/events` 的 SSE 流消费。慢订阅者丢最旧事件，
绝不让页面读取速度反过来阻塞读写链路。
`quality` 三态：

| 值 | 含义 |
|---|---|
| `good` | 在 `stale_after` 内，可直接用于决策 |
| `stale` | 超时未刷新，必须重读 |
| `error` | 上次读失败，硬件可能离线 |

**关键规则**：LLM 上下文里出现的任何数值都必须带 `quality`。
模型不应该看到一个没有时间戳的数字然后假设它现在是有效的。

### policy/ — 判定层

纯函数式：`(command, shadow_snapshot) → PolicyDecision`。
不产生副作用，不起 IO，便于单测与回放。

判定顺序（短路，与 `policy/engine.py` 一致）：

1. **静态拒绝**：点不存在、不可写、值类型不符。
2. **量程**：超出档案或策略量程。
3. **急停短路**：`PolicyContext.emergency` 为真时直接放行（只保留前两条）。
   它不是 `DeviceCommand` 的字段——只有 `CommandGateway.emergency_stop()`
   能置位，Skill/第三方代码伪造不了。
4. **设备状态**：设备离线，或该点影子状态为 `error`。
5. **互锁**：任一 `InterlockRule` 的条件成立（状态不可信时 fail-closed）。
6. **频率**：距上次同点写入不足 `min_interval`。
7. **批量规模**：单次操作影响点数超过 `max_points_per_command`。
8. **确认**：风险等级 ≥ 阈值，或命中 `RequireConfirmRule`。
9. **放行**。

### gateway.py — 唯一写入口

**启动时必须先 `gateway.refresh()` 预热影子状态。**
互锁是 fail-closed 的：读不到条件点就按"条件成立"处理。不预热的话，
启动后第一次写入会被所有互锁拦下，看起来像系统坏了，实际是在正确地
拒绝在"状态未知"时动手。

```
write(cmd):
  1. 冻结影子状态快照
  2. decision = policy.evaluate(cmd, snapshot)
  3. deny    → 返回 rejected，记审计，不碰硬件
     confirm → 返回 confirm_pending，等待带 token 的重放
     allow   → 继续
  4. device.write_point()          # 编码 + 传输
  5. 回读 device.read_point()
  6. 比对；不一致 → status=verify_mismatch，触发告警
  7. shadow.update() + audit.record()
  8. 返回 receipt
```

第 5 步不是可选项。工业现场最常见的事故形态是"命令发出去了，设备没动"。

回读不一致统一返回 `verify_mismatch`。若设备档案标记 `exclusive_write: false`
（PLC 等其他主站也可能写同一批点），回执仍返回 `verify_mismatch`，但额外填
`CommandReceipt.warning`，审计记录同步带 `warning`，CLI 显示 `[告警]`。
这是最小方案：不推断是谁写成功、不做写入权协商或仲裁，也不因此重试写入。

### skills/ — 意图层

Skill 是**代码定义的富操作**，不是模型临时拼装的原语。一个 Skill 通常组合多个点：

```python
class SetSceneSkill(Skill):
    """把房间切到指定场景：关主灯、开氛围灯、空调设 26℃。"""
```

为什么不让模型直接拼 `write_coil(2, 0)`：因为意图层才有语义，才能做整体校验
（"这个场景需要 7 个点同时变化，其中一个是高风险回路"），也才能被审计成人话。

### agent/ — 推理层

```
handle(user_text):
  context = build_context(system_prompt, skills_catalog, shadow_snapshot)
  for step in range(max_steps):
      turn = await llm.complete(context)
      if turn.tool_calls:
          results = await dispatch(turn.tool_calls)   # 串行执行同轮多个调用
          context.append(turn, results)
          continue
      return turn.text
  return "达到单轮最大步数，已中止。"
```

约束：
- `max_steps` 默认 8。电控场景不需要长链推理，步数多通常是模型在瞎试。
- 同一轮的多个工具调用**串行**执行，结果**合并成一条** `tool_result` 消息回灌。
  并发写同一台设备会产生不可预期的交错，而变位频率是按单个点判定的，
  拦不住跨点的组合问题。
- 任何一步的 `receipt.status != "applied"` 都要作为 `is_error` 结果回给模型，
  而不是静默重试。

## 3. 扩展点

| 想加什么 | 动哪里 |
|---|---|
| 新协议（OPC UA / MQTT / KNX） | `transport/` 新增实现，`TransportKind` 加枚举 |
| 新设备型号 | `config/devices/` 加一份 YAML，不用改代码 |
| 新业务操作 | `skills/builtin/` 加一个 Skill 类 |
| 新安全规则 | `policy/engine.py` 加规则类型；`config/policy.yaml` 加实例 |
| 换模型 | `agent/llm.py` 实现 `LLMClient` 协议 |
| 换交互形态（HTTP / 语音） | `server.py` 或 `cli.py`，`AgentSession` 不变 |

## 4. 先前待决项与结论

这几处骨架曾给出保守默认值，当前结论如下：

1. **确认 token 的时效与作用域**：已定为单次、单点、120 秒，签名绑定设备/点/值/规则/
   签发时刻/风险等级/actor/reason；复核使用 token 中的原始风险等级并跳过签发它的那条
   确认规则，其余规则按最新影子状态重新判定。`preview()` 签发的预演 token 不可执行，
   且支持带 `grant_id` 预演。执行前标记 used（`gateway.confirm()` 的 used-token 表保留
   到过期后 5 分钟；该表为进程内，跨进程共享密钥依赖单入口部署）；急停会作废此前签发
   的 token，跨进程急停闩锁与代次持久化于 `schedules/estop_state.db`（启用调度时）。
2. **影子状态的刷新策略**：已定并实现——后台轮询（默认 1s 刷全部点），
   `runtime.yaml` 可切回 `pull`；点数超过 ~200 会 warning，建议缩小刷新范围。
3. **写失败的重试语义**：传输层重试 vs 业务层重试。当前规定**传输层可重试读，
   写绝不重放**——写命令重放可能导致重复动作。
4. **多主站冲突**：已定（最小方案）——设备级 `exclusive_write: false` 标记；
   回读不一致仍是 `verify_mismatch`，但降级为 `warning`（回执、审计、CLI 三类可见），
   不做仲裁与写入权协商。现场多主站现象仍待 M6.6 验证。
5. **策略热更新**：已实现——`POST /api/policy/reload` 在运行中的服务内重新装载
   `policy.yaml`，解析/引用校验失败、文件缺失或规则被清空时返回 400 且旧策略继续生效；
   替换是原子引用赋值，一次判定永远使用同一份配置。确认 token 仍在执行前按新策略
   复核，热更新新增的确认规则会使旧 token 被拒绝。
6. **写前预演**：`CommandGateway.preview()` 与 `set --dry-run` 复用同一把写锁、
   同一份快照与同一条策略入口，只刷新互锁条件点（读），不写硬件、不写审计，返回的
   预演 token 不可用于 `confirm()`。预演不是承诺：状态可能在预演与执行之间变化。
7. **实时推送（D9 已补做）**：`ShadowState` 变更监听器 + `ShadowBroadcaster`
   + `GET /api/events`（SSE）。推送只负责“最新状态尽快到页面”；`quality`（含真实
   陈旧）、`halted`、`audit_degraded` 与 `poller` 仍以 `/api/state` 为准——SSE 正常
   时把它降为 5s 低频对账，断线时恢复 1s 轮询并按指数退避重连。
   前端**不**用本地时钟按 `read_at` 推陈旧：值不变的点不会产生事件，本地判陈旧会把
   健康点误标成 `stale`。慢客户端丢最旧事件，不反压设备读写。
