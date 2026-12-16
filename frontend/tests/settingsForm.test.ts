import { describe, expect, it } from 'vitest'
import {
  diffFromForm,
  draftFromForm,
  emptyForm,
  formFromProvider,
  parseHeaders,
  validateProviderForm,
} from '../src/settingsForm'
import type { ProviderSettings } from '../src/types'

function provider(overrides: Partial<ProviderSettings> = {}): ProviderSettings {
  return {
    name: 'deepseek',
    kind: 'openai_compat',
    model: 'deepseek-chat',
    base_url: 'https://api.deepseek.com/v1',
    api_key_env: 'DEEPSEEK_API_KEY',
    key_set: true,
    key_source: 'env',
    supports_tools: true,
    supports_tool_choice: true,
    strict_tools: false,
    system_role: 'system',
    max_tokens_field: 'max_tokens',
    max_tokens: 4000,
    temperature: null,
    timeout_s: 60,
    effort: 'medium',
    extra_headers: {},
    origin: 'base',
    removable: false,
    is_default: false,
    ...overrides,
  }
}

describe('formFromProvider', () => {
  it('把后端字段摊成可编辑字符串，且不预填已有密钥', () => {
    const form = formFromProvider(provider({ temperature: 0.3 }))

    expect(form.model).toBe('deepseek-chat')
    expect(form.baseUrl).toBe('https://api.deepseek.com/v1')
    expect(form.temperature).toBe('0.3')
    expect(form.maxTokens).toBe('4000')
    // 密钥不回显：表单里永远是空的
    expect(form.apiKey).toBe('')
  })

  it('extra_headers 以 JSON 文本承载', () => {
    const form = formFromProvider(provider({ extra_headers: { 'X-Title': 'sb' } }))
    expect(JSON.parse(form.extraHeaders)).toEqual({ 'X-Title': 'sb' })
  })
})

describe('draftFromForm', () => {
  it('没填新密钥时不发送 api_key（避免把已有密钥清掉）', () => {
    const draft = draftFromForm(formFromProvider(provider()))
    expect('api_key' in draft).toBe(false)
    expect('clear_api_key' in draft).toBe(false)
  })

  it('填了新密钥才发送，清除用显式标志', () => {
    const form = formFromProvider(provider())
    form.apiKey = '  sk-new  '
    expect(draftFromForm(form).api_key).toBe('sk-new')
    expect(draftFromForm(formFromProvider(provider()), { clearKey: true }).clear_api_key).toBe(true)
  })

  it('temperature 留空发 null（显式清空），填了转数字', () => {
    const blank = draftFromForm(formFromProvider(provider({ temperature: 0.5 })))
    expect(blank.temperature).toBe(0.5)

    const form = formFromProvider(provider({ temperature: 0.5 }))
    form.temperature = ''
    expect(draftFromForm(form).temperature).toBeNull()
  })

  it('数字字段非法时报错而不是发出 NaN', () => {
    const form = formFromProvider(provider())
    form.maxTokens = '0'
    expect(() => draftFromForm(form)).toThrow('max_tokens')

    const slow = formFromProvider(provider())
    slow.timeoutS = 'abc'
    expect(() => draftFromForm(slow)).toThrow('timeout_s')

    const hot = formFromProvider(provider())
    hot.temperature = '3'
    expect(() => draftFromForm(hot)).toThrow('temperature')
  })

  it('未知 kind 回退成 openai_compat', () => {
    const form = emptyForm()
    form.kind = 'gpt-like'
    expect(draftFromForm(form).kind).toBe('openai_compat')
  })
})

describe('parseHeaders', () => {
  it('空文本视为无请求头', () => {
    expect(parseHeaders('')).toEqual({})
    expect(parseHeaders('   ')).toEqual({})
  })

  it('拒绝非对象与非字符串值', () => {
    expect(() => parseHeaders('[1,2]')).toThrow('JSON 对象')
    expect(() => parseHeaders('not json')).toThrow('JSON')
    expect(() => parseHeaders('{"X-N": 1}')).toThrow('X-N')
  })
})

describe('diffFromForm', () => {
  it('没有改动时提交空差异，不会把整份配置固化进覆盖层', () => {
    const base = provider()
    expect(diffFromForm(base, formFromProvider(base))).toEqual({})
  })

  it('只提交改动过的字段', () => {
    const base = provider()
    const form = formFromProvider(base)
    form.model = 'deepseek-reasoner'
    expect(diffFromForm(base, form)).toEqual({ model: 'deepseek-reasoner' })
  })

  it('清空 temperature 也算法改动（发 null）', () => {
    const base = provider({ temperature: 0.5 })
    const form = formFromProvider(base)
    form.temperature = ''
    expect(diffFromForm(base, form)).toEqual({ temperature: null })
  })

  it('新建 provider 的原值为空，差异即全量', () => {
    const placeholder = provider({ model: '', base_url: null, key_set: false })
    const form = emptyForm()
    form.model = 'my-model'
    form.baseUrl = 'https://gw.example.com/v1'
    const draft = diffFromForm(placeholder, form)
    expect(draft.model).toBe('my-model')
    expect(draft.base_url).toBe('https://gw.example.com/v1')
    // 占位条目的 kind 已经是 openai_compat，没变就不该写进覆盖层
    expect(draft.kind).toBeUndefined()
  })

  it('新密钥与显式清除都原样保留', () => {
    const base = provider()
    const form = formFromProvider(base)
    form.apiKey = 'sk-x'
    expect(diffFromForm(base, form, { clearKey: true })).toMatchObject({
      api_key: 'sk-x',
      clear_api_key: true,
    })
  })
})

describe('validateProviderForm', () => {
  it('只有 openai_compat 强制要求 Base URL', () => {
    expect(validateProviderForm('openai_compat', 'm', '')).toContain('Base URL')
    expect(validateProviderForm('anthropic', 'm', '')).toBeNull()
    expect(validateProviderForm('anthropic', '  ', '')).toBe('model 不能为空')
    expect(validateProviderForm('openai_compat', 'm', ' https://x/v1 ')).toBeNull()
  })
})
