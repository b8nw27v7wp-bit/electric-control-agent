/**
 * 实时热力图只挑关键量（方案 A 收口）。
 *
 * 全部点位逐台铺开有 185 个点，按设备类别聚合也有 56 行，右栏根本看不过来；
 * 这里按「机房 × 设备类别 × 指标」手选 18 行（不超过原 56 行的 1/3）：
 * - `run` / `fault`：该类设备的运行台数 / 故障台数（0..台数）；
 * - 其它值：该组模拟量设定/实际开度的逐台均值（如送风温度设定、风量设定、阀开度）。
 *
 * 选型口径：每机房保留 1–3 个最能代表负载与安全状态的量；配电监测（kW/V/A）
 * 已在「实时用电」折线图里，不重复上热力图。
 */
export interface HeatPick {
  device: string
  group: string
  /** `run` / `fault`，或模拟量角色名（如 temp_setpoint、valve_opening）。 */
  metric: string
}

export const HEAT_PICKS: readonly HeatPick[] = [
  { device: 'chiller_plant', group: 'chiller', metric: 'run' },
  { device: 'chiller_plant', group: 'chiller', metric: 'fault' },
  { device: 'chiller_plant', group: 'cooling_pump', metric: 'run' },
  { device: 'heating_plant', group: 'boiler', metric: 'run' },
  { device: 'heating_plant', group: 'steam_gen', metric: 'run' },
  { device: 'dhw_plant', group: 'dhw_mid_zone_pump', metric: 'run' },
  { device: 'dhw_plant', group: 'dhw_bldg6_pump', metric: 'run' },
  { device: 'heat_exchanger_plant', group: 'hx_control_pump', metric: 'run' },
  { device: 'heat_exchanger_plant', group: 'hx', metric: 'valve_opening' },
  { device: 'water_pump_room', group: 'water_mid_zone_pump', metric: 'run' },
  { device: 'water_pump_room', group: 'water_low_zone_pump', metric: 'run' },
  { device: 'medical_gas_plant', group: 'oxygen_pump', metric: 'run' },
  { device: 'power_distribution_room', group: 'hv_cabinet', metric: 'run' },
  { device: 'power_distribution_room', group: 'main_breaker', metric: 'run' },
  { device: 'fresh_air_plant', group: 'fresh_air_unit', metric: 'run' },
  { device: 'fresh_air_plant', group: 'fresh_air_unit', metric: 'temp_setpoint' },
  { device: 'fresh_air_plant', group: 'diffuser', metric: 'airflow_setpoint' },
  { device: 'fresh_air_plant', group: 'air_valve', metric: 'setpoint' },
]
