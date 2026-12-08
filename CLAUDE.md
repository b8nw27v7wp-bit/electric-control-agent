# switchboard — 工程约定

电控智能体 harness。先读 `README.md` 的「设计立场」与 `docs/architecture.md`，再动代码。

## 不可违反的约束

1. **不新增旁路。** 任何写到硬件的能力都必须经过 `CommandGateway.write()`。
   如果你发现某处直接调 `Device.write_point()` 或 `Transport.write()`，那是 bug。
2. **Skill 不碰设备地址。** Skill 只认领域参数（`circuit`、`level`、`percent`），
   设备与点的映射由 `SkillContext` 注入的 `DeviceResolver` 完成。
3. **写后必回读。** 新增写路径时保留 `verify_readback=True` 语义，不要为了"快"关掉。
4. **急停路径不引入异步等待。** `emergency_stop()` 不得调用 LLM、不得弹确认、不得排队。
5. **状态带时间戳。** 任何返回给 LLM 的读数都要能追溯 `read_at` 与 `quality`。

## 代码风格

- Python 3.11+，`from __future__ import annotations` 一律写在文件头。
- 领域模型全部用 pydantic v2 `BaseModel`；不要用 dataclass 表达需要校验的东西。
- 异步统一 `async def`；不要在 `async` 函数里调用阻塞 IO。
- 公开接口写 docstring，说明**契约**（前置条件、异常、副作用），不要复述签名。
- 数值单位一律进字段名或 `unit` 字段（`temperature_c`、`power_kw`），不靠注释。

## 实现顺序

骨架里 `raise NotImplementedError` 的地方按这个顺序补（1–5 已落地；剩下的都是现场项，见 `docs/harness-plan.md` 的 M6）：

1. `transport/modbus_tcp.py` → `transport/modbus_rtu.py`
2. `skills/builtin/*`
3. `agent/loop.py`
4. 策略互锁的状态订阅
5. 审计持久化

## 测试

- `tests/` 用 Mock 传输层，不连真实硬件。
- 每个策略规则至少一条正例、一条反例。
- 回读不一致的场景必须有测试（模拟写入成功但回读值未变）。
