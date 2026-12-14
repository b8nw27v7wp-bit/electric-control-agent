# P1 现场执行清单

> 对应 `docs/advance-plan.md` P1.1–P1.6。所有任务都需要真实硬件与现场配合人；
> mock 演练只能证明流程，不能替代验收证据。
> 现场步骤与排障见 [`docs/p1-runbook.md`](p1-runbook.md)。

## 0. 开工前

- [ ] 硬件清单已确认：型号、TCP/RTU、`unit_id`、可用测试回路
- [ ] 安全测试点已确认（建议备用回路 `relay_8`），现场配合人到位
- [ ] 串口/网络未被组态软件、调试助手占用
- [ ] 配置快照已备份；保留 mock 配置用于回滚
- [ ] 设备档案按 [`docs/field/`](field/) 的模板填好
- [ ] 信号表、策略、场景按 [`field/policy-scene-checklist.md`](field/policy-scene-checklist.md) 确认
- [ ] RTU 环境已装 `pip install -e ".[modbus]"`（含 pyserial）
- [ ] 审计目录可写、磁盘空间足够
- [ ] 出发前已跑过离线 TCP 演练：
      `python scripts/field_rehearsal.py --config config --soak-duration 120`
      （证据 `docs/field/evidence/tcp-rehearsal.json`；只证明流程，不替代现场验收）
- [ ] **地址与字序未通过 `--expect-raw` 前，不进行任何写入**

证据文件统一放在 `docs/field/evidence/`（或现场目录），命名：

```
p1-<YYYYMMDD>-<task>-<device>.json
```

## 1. P1.1 Modbus TCP 只读核对

```powershell
switchboard devices --config config
switchboard read <device> <point> --raw --config config
python scripts/hardware_check.py --config config --json `
    --expect-raw <device>.<point>=0x1234,0x5678 `
    --expect <device>.<point>=<工程值> `
    > docs/field/evidence/p1-<date>-tcp-readonly-<device>.json
```

通过标准：

- [ ] 连接成功，没有 `[warn] … 连接失败`
- [ ] 每个点 `quality=good`
- [ ] `--expect-raw` 与设备手册的原始字一致
- [ ] `--expect` 的工程值一致（缩放、字序一起验）
- [ ] 报告 `ok=true`、退出码 0

记录：`unit_id`、地址、dtype、原始字、`read_at`、报告路径。

## 2. P1.2 Modbus TCP 安全点写入与急停

**前置：P1.1 全部 PASS。**

```powershell
python scripts/hardware_check.py --config config `
    --write <device>.<safe_point>=on --json `
    > docs/field/evidence/p1-<date>-tcp-write-<device>.json

switchboard read <device> <safe_point> --raw --config config
switchboard audit --file audit/audit.jsonl --tail 5 --json
```

通过标准：

- [ ] 写入回执 `status=applied`、`verified=true`、`audit_ok=true`
- [ ] 回读值与请求值一致
- [ ] 审计文件里能查到同一条记录（设备、点、请求值、`verified`）
- [ ] 急停在允许时执行：全部回路 `applied`、`final=false`

## 3. P1.3 Modbus RTU 单从站

**前置：P1.1/P1.2 已完成（先排除协议与档案问题）。**

```powershell
python scripts/hardware_check.py --config config --device <device> --json `
    > docs/field/evidence/p1-<date>-rtu-readonly-<device>.json
```

记录串口参数：`port`、`baudrate`、`bytesize`、`parity`、`stopbits`、`timeout_s`、`unit_id`。

通过标准：

- [ ] 串口打开成功（缺 pyserial 会报 `TransportUnavailable`）
- [ ] 只读核对全部 PASS
- [ ] 写入安全点 → `applied` + `verified=true`
- [ ] 审计可查

## 4. P1.4 RTU 多从站与断线重连

**前置：P1.3 单从站通过。**

```powershell
# 同一 config 下多份档案指向同一 COM 口，用 unit_id 区分
python scripts/hardware_check.py --config config --json `
    > docs/field/evidence/p1-<date>-rtu-multislave.json

# 断线重连：拔掉串口 → 观察 quality=error → 插回 → 下一轮 poll 恢复
switchboard read <device> <point> --raw --config config
```

通过标准：

- [ ] 同一 COM 口的串口参数完全一致（否则装载期报错）
- [ ] 每个从站都能独立读写，`unit_id` 正确
- [ ] 断线后读 `quality=error`，不崩、不误写
- [ ] 恢复后自动重连，读数回到 `good`
- [ ] 写命令不重放（审计里没有重复的写记录）

## 5. P1.5 `word_order` 现场核对

**前置：已知该点应有的工程值（手册或现场仪表）。**

```powershell
python scripts/word_order_probe.py --config config `
    --point <device>.<32位点> --expect <已知工程值> --json `
    > docs/field/evidence/p1-<date>-word-order-<device>.json
```

通过标准：

- [ ] 记录原始字（两个字）与 big/little 两种解码
- [ ] 只有一种字序与已知值一致 → 建议值明确
- [ ] 档案 `word_order` 与建议值一致；不一致时改档案并**重新只读核对**
- [ ] 两种都匹配（如值为 0）→ 换一个非对称的已知值再测
- [ ] 两种都不匹配 → 查地址、dtype、scale/offset，不要猜字序

## 6. P1.6 多主站最小方案

**前置：P1.2 通过，且确认 PLC 也会写同一批寄存器。**

```yaml
exclusive_write: false
```

预期：

- [ ] 回读不一致时 `status=verify_mismatch`（本次写入未确认）
- [ ] `CommandReceipt.warning` 非空，审计记录带 `warning`
- [ ] CLI 显示 `[告警]`，不判定为设备故障
- [ ] 不做仲裁、不重试写入

现场记录一次真实现象（PLC 改写、总线干扰或本系统未生效），写进验收记录。

## 7. 收尾

- [ ] 所有证据文件已归档，文件名与任务对应
- [ ] 按 [`docs/acceptance-record-template.md`](acceptance-record-template.md) 填写验收记录
- [ ] 遗留项进 v2 backlog
- [ ] 恢复 mock 配置或保留现场配置快照，写清回滚步骤

## 8. 模拟演练边界

P1 的流程已在两个层级上排练过，见 [`docs/field/p1-rehearsal-mock.md`](field/p1-rehearsal-mock.md)：

- MockTransport：`hardware_check` 只读/写入/急停、`word_order_probe`。
- 真实 Modbus TCP 协议：`tests/test_p1_simulation.py` 6 项，覆盖只读核对、写入回读与审计、
  big/little 字序、从站异常码、设备离线、多主站告警。
- RTU 运行时：`tests/test_p1_rtu_simulation.py` 3 项，覆盖同口多从站、读超时重连、写不重放。

它证明了命令、字段与证据格式可用，但**不能**关闭任何 P1 现场任务：
真机的地址、字序、串口时序、异常码与多主站行为都必须有现场证据。
