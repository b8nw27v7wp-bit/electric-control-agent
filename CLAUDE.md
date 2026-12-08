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

骨架里的 1–5 已全部落地；剩余为现场项（见 `docs/harness-plan.md` 的 M6）。
实现顺序保留作回顾：

1. `transport/modbus_tcp.py` → `transport/modbus_rtu.py`
2. `skills/builtin/*`
3. `agent/loop.py`
4. 策略互锁的状态订阅
5. 审计持久化

## M6 状态（2026-12-08）

已落地的离线项（有测试，不代表真机验证）：

- 档案级 `word_order: big|little`（默认 `big`，只影响 int32/uint32/float32；
  字内字节序始终 big）。
- 档案级 `exclusive_write`（默认 `true`）。`false` 时回读不一致仍返回
  `verify_mismatch`，但 `CommandReceipt.warning` 非空、审计记录带 `warning`、
  CLI 显示 `[告警]`；不做仲裁。
- 地址基准核对入口：`switchboard read DEVICE POINT --raw`；
  `scripts/hardware_check.py`（默认只读，`--expect-raw` / `--expect` / `--write` /
  `--estop` / `--json`；写入一律经 `CommandGateway`，没有跳过回读的开关）。
- 现场/交付工具：`scripts/word_order_probe.py`（字序判定）、`scripts/soak.py`
  （稳定性浸泡）、`scripts/archive_release.py`（带 SHA256 manifest 的归档）。
- 模拟证据：`tests/test_p1_simulation.py` 6 项（真实 pymodbus TCP）、
  `tests/test_p1_rtu_simulation.py` 3 项（假串口 client）、`tests/test_p2_drills.py` 3 项。
- `switchboard selftest` 8/8；`tests/` 175 项；pytest / ruff / mypy 全绿。
- Mock 初值预置与 `/api/mock/seed` 都按档案 `word_order` 编码。

仍需现场或真实 key，不得写成已完成：

- M6.3 RTU 真实串口、M6.4 TCP 真设备、M6.5 8h 稳定性、M6.6 多主站现场现象。
- M4.6 真模型冒烟（需要厂商 key）。

## 测试

- `tests/` 不连真实硬件：默认 Mock 传输层；TCP 用进程内 pymodbus 从站，
  RTU 用假串口 client。
- 每个策略规则至少一条正例、一条反例。
- 回读不一致的场景必须有测试（模拟写入成功但回读值未变）。
