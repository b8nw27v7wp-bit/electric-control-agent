/**
 * 医院 8 个机房的监看设备（只读档案，见 config/devices/*.yaml）。
 *
 * 设备状态模块只展示这些机房；热力图/折线图仍由原有演示回路（继电器板、电表）驱动，
 * 保持原有看板模块不变。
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
