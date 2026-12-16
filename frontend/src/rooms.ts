/**
 * 医院 8 个机房设备（见 config/devices/*.yaml）。
 *
 * 设备状态模块优先展示这些机房（档案缺失时退回全部设备）；热力图覆盖全部
 * 实时设备；模拟控制入口对所有 mock 设备开放（包括机房 Mock 点表）。
 */
const ROOM_IDS = new Set([
  'heating_plant',
  'chiller_plant',
  'dhw_plant',
  'heat_exchanger_plant',
  'water_pump_room',
  'medical_gas_plant',
  'power_distribution_room',
  'fresh_air_plant',
])

export function isRoomDevice(id: string): boolean {
  return ROOM_IDS.has(id)
}
