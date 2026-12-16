/**
 * 模拟控制对话框的初值解析。
 *
 * 契约：布尔点位只接受明确的真/假写法（true/false、1/0、on/off、开/关、是/否），
 * 空串与拼写错误一律报错；数值点位必须是非空、有限数字（拒绝 NaN 与 Infinity）。
 */
export type MockSeedParse =
  | { ok: true; value: boolean | number }
  | { ok: false; error: string }

const TRUE_WORDS = new Set(['1', 'true', 'on', '开', '是'])
const FALSE_WORDS = new Set(['0', 'false', 'off', '关', '否'])

export function isBoolPointKind(kind: string): boolean {
  return kind === 'coil' || kind === 'discrete_input'
}

export function parseMockSeedValue(kind: string, input: string): MockSeedParse {
  const raw = input.trim()
  if (!raw) {
    return { ok: false, error: '请输入值（true/false 或数字）' }
  }
  if (isBoolPointKind(kind)) {
    const lowered = raw.toLowerCase()
    if (TRUE_WORDS.has(lowered)) return { ok: true, value: true }
    if (FALSE_WORDS.has(lowered)) return { ok: true, value: false }
    return { ok: false, error: '布尔点位只接受 true/false（或 1/0、on/off、开/关）' }
  }
  const value = Number(raw)
  if (!Number.isFinite(value)) {
    return { ok: false, error: '请输入有限的数字' }
  }
  return { ok: true, value }
}
