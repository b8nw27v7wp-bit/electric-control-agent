# TCP 现场流程离线演练

- 时间：2026-12-14T05:56:52.461003+00:00 → 2026-12-14T05:58:54.830779+00:00
- 源配置：`config`
- 模拟器：`127.0.0.1:60764`，units={'energy_meter': 1, 'relay_board_1': 2}
- 性质：**离线演练**，不替代真机、RTU、8h 与物理急停验收。

| 步骤 | 结果 | 说明 |
|---|---|---|
| word_order | PASS | raw=0x404C 0xCCCD 建议=big |
| hardware_check | PASS | 检查 21 项 |
| soak | PASS | 60 次 applied，Task 泄漏=无，审计 60 条 |

**总结果：通过**
