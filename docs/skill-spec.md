# Skill 规格

Skill 是模型唯一能调用的东西。它把领域意图翻译成一个或多个 `DeviceCommand`。

## 为什么 Skill 是代码定义的

三个理由：

1. **可校验**：参数在进模型之前就由 JSON Schema 约束（`strict: true`），
   模型产出 `circuit: "三号"` 这种非法值会被 API 层挡掉。
2. **可审计**：一次"切场景"在日志里是一条记录，不是七条孤立写入。
3. **可整体判定**：策略引擎看到的是这个 Skill 的**全部**命令，
   能判断"这组变化里有一个高风险回路"从而要求确认。

## 契约

```python
class Skill(ABC):
    name: str                      # snake_case，进工具名
    description: str               # 给模型看的一句话，写清"什么时候该用"
    risk: RiskLevel                # READ / LOW / MEDIUM / HIGH
    args_model: type[BaseModel]    # 参数模型，导出 JSON Schema

    def tool_schema(self) -> dict: ...

    @abstractmethod
    async def run(self, args: BaseModel, ctx: SkillContext) -> SkillResult: ...
```

### 参数用信号名，不用设备地址

写类 Skill 的参数一律是 `config/signals.yaml` 里的**信号名**：

```python
result = await skill.run(SetSwitchArgs(target="living_light", on=True), ctx)
```

不是 `relay_board_1` + `relay_1`，更不是线圈地址 `2`。翻译由
`DeviceResolver` 完成，Skill 自己不做映射：

```python
device, spec = ctx.resolve(args.target)   # → (Device, PointSpec)
receipt = await ctx.gateway.write(DeviceCommand(device_id=device.id, point=spec.name, ...))
```

三个理由：

- **换硬件不动上层。** 把 `living_light` 指到新板子，Skill 与提示词都不用改。
- **白名单。** 模型只能说出信号表里有的名字，说不出一个它猜的地址。
- **审计说人话。** 日志里是「客厅主灯」，不是 `relay_1`。

信号表在装载期**急切校验**：指向不存在的设备或点会直接报错，不会等到模型第一次调用。

### name

- snake_case，动词开头：`set_switch`、`read_meter`、`set_scene`。
- 全局唯一。两个 Skill 重名，注册时直接报错。

### description

这段文字直接进模型的工具列表。写**何时调用**，不要写实现细节：

- ✅ `"关闭或打开指定回路。当用户提到某个灯具、插座、回路的开关状态时使用。"`
- ❌ `"调用 gateway.write 写 coil 寄存器。"`

### risk 与策略的配合

| 等级 | 典型场景 | 策略默认 |
|---|---|---|
| `READ` | 抄表、查状态 | 直接放行 |
| `LOW` | 照明开关 | 放行，记审计 |
| `MEDIUM` | 大功率回路、电机 | 放行，受互锁与量程约束 |
| `HIGH` | 全站断电、改写保护定值 | 要求确认，且必须带理由 |

`risk` 是 Skill 的**声明**，实际判定由 `policy.yaml` 决定。
声明与策略冲突时**取更严格的**。

### run() 的规则

- 只能通过 `ctx.gateway` 读写，不允许拿到 `Device` 或 `Transport`。
- 返回 `SkillResult`，不要抛异常来表达业务失败——
  业务失败要作为 `is_error` 的 tool_result 回给模型，让它自己纠正。
  只有编程错误（参数类型不对、内部不变量被破坏）才抛。
- 不思考、不调 LLM。Skill 是确定性的。

## SkillResult

```python
class SkillResult(BaseModel):
    ok: bool
    summary: str                       # 一句话，直接进 tool_result 给模型看
    data: dict[str, Any] = {}          # 结构化附加信息
    receipts: list[CommandReceipt] = [] # 每个命令的执行回执
```

`summary` 要包含**回读确认**，不要只写"已发送"：

- ✅ `"3号照明回路已断开，回读确认 relay_3=false。"`
- ❌ `"命令已下发。"`

部分成功要如实说：

- `"场景切换完成 6/7：relay_7 因互锁规则 IL-2 被拒绝（总闸处于闭合状态）。"`

## 并发与顺序

一个 Skill 内的多个命令**串行**执行，因为现场设备常有顺序依赖
（先断负载再断主回路）。跨 Skill 的并发由 `agent/loop.py` 负责。

需要并发的场景（如同时读 20 个电表）用单独的 `READ` Skill，
在内部用 `asyncio.gather`，不要靠模型发起并行工具调用。

## 内置 Skill 清单

| name | risk | 参数 | 说明 |
|---|---|---|---|
| `set_switch` | LOW | `target`, `on` | 开关单个信号 |
| `set_switches` | LOW | `targets`, `on` | 一次开关多个开关量信号（整批交给 `write_many`，待确认项一起进入确认队列） |
| `set_level` | LOW | `target`, `percent` | 调光/调速，0–100% |
| `set_value` | LOW | `target`, `value` | 角度（风向 °）等非百分比、非温度的数值设定点（工程值） |
| `set_scene` | MEDIUM | `scene` | 场景：一组信号切到预设状态 |
| `read_meter` | READ | `targets` | 读取一组信号的当前值 |
| `list_devices` | READ | — | 列出设备、信号与场景名（供模型自查） |
| `emergency_stop` | HIGH | `device_id?` | 急停。**不在模型可调用列表内**，见下 |

`set_scene` 只认信号名，把整组 `DeviceCommand` 一次交给 `gateway.write_many()`，
让策略看到「这批一共动 N 个点」这个整体属性。执行语义是尽力而为 + 如实报告，
不回滚（见 `docs/policy-spec.md` §待决）。

### 关于 emergency_stop

急停是唯一**不注册给模型**的 Skill。它只通过确定性入口暴露：

- CLI：`switchboard stop [--device X]`
- HTTP：`POST /api/estop`
- 硬件：外部急停按钮直连（不经本系统）

理由见 `README.md` 设计立场第 4 条。任何"让模型决定要不要急停"的设计都是错的——
模型判断失误的代价是人的安全。

## 新增 Skill 的检查清单

- [ ] `description` 写的是触发条件，不是实现
- [ ] `risk` 定级保守（拿不准就往上抬一级）
- [ ] `run()` 里没有任何直接的设备/传输访问
- [ ] 每条命令都带 `reason`（进审计日志）
- [ ] 部分失败有明确的 `summary`
- [ ] 有对应的策略规则（量程、互锁、频率）
- [ ] `tests/` 里至少覆盖正例、拒绝、回读不一致三种情况
