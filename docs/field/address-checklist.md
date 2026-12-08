# 地址与字序核对表

> 对应 `docs/advance-plan.md` P1.1 / P1.5 的现场前置工作。
> **没有全部 PASS 之前，不进行任何写入。**

## 1. 换算规则

设备档案里的 `address` 是 **0-based 协议地址**，直接作为 Modbus PDU 起始地址：

| 手册展示编号 | 协议地址 | 说明 |
|---|---|---|
| 00001 | 0 | coil |
| 10001 | 0 | discrete_input |
| 30001 | 0 | input_register |
| 40001 | 0 | holding_register |
| 40003 | 2 | 手册编号减 1 |

不要用「40001 → 1」的偏移去猜；以手册的**功能码 + 偏移**为准。

## 2. 逐点核对表

复制下表，一行一个点。示例行来自 mock 配置，现场请替换。

| 信号 | 设备 | 点名 | 手册编号 | 协议地址 | kind | dtype | scale/offset | word_order | 期望原始字 | 实测原始字 | 期望工程值 | 实测工程值 | 结果 | 备注 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 总功率 | energy_meter | power_total | 40101 | 100 | holding_register | float32 | 1.0 / 0 | big | 0x404C,0xCCCD | | 3.2 kW | | | |
| A相电压 | energy_meter | voltage_l_n | 30001 | 0 | input_register | uint16 | 0.1 / 0 | — | 0x0898 | | 220.0 V | | | |
| 走廊灯 | relay_board_1 | relay_2 | 00003 | 1 | coil | bool | — | — | 0x0000 / 0x0001 | | off / on | | | |
| 主灯调光 | relay_board_1 | dim_1 | 40011 | 10 | holding_register | uint16 | 1.0 / 0 | — | 0x003C | | 60 % | | | |

`结果` 只填 PASS / FAIL。FAIL 时在备注写清是「原始字不符」还是「原始字对、工程值不符」：
前者查地址/kind，后者查 scale/offset/word_order。

## 3. 只读核对命令

```powershell
# 单点：地址、原始字、dtype、字序、read_at
switchboard read <device> <point> --raw --config config

# 原始字与手册一致（可重复给多个点）
python scripts/hardware_check.py --config config `
    --expect-raw energy_meter.power_total=0x404C,0xCCCD `
    --expect-raw energy_meter.voltage_l_n=0x0898

# 工程值核对：缩放、量程、字序一起验
python scripts/hardware_check.py --config config `
    --expect energy_meter.voltage_l_n=220.0
```

全部 PASS 后，把 `--json` 报告原样归档（文件名带日期与设备型号）。

## 4. 32 位字序判定

1. 用**已知寄存器/已知工程值**读取，记录原始两个字。
2. 按 `big` 解码，若工程值与已知值一致 → `word_order: big`。
3. 若原始字高低颠倒后一致 → 改档案为 `word_order: little`，重新只读核对。
4. 不要用「改到读数看起来对」的方式猜；必须能解释每个原始字。

## 5. 签核

| 项目 | 记录人 | 日期 | 结论 |
|---|---|---|---|
| 地址换算复核 | | | |
| 原始字核对 | | | |
| 工程值核对 | | | |
| 字序确认 | | | |
