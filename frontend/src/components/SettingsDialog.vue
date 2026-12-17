<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { useSettings } from '../composables/useSettings'
import {
  diffFromForm,
  emptyForm,
  formFromProvider,
  maskedHeaderKeys,
  validateProviderForm,
} from '../settingsForm'
import type { ProviderFormState } from '../settingsForm'
import type { ProviderDraft, ProviderSettings } from '../types'

const props = defineProps<{
  authToken?: string
}>()

const emit = defineEmits<{
  close: []
  changed: []
  toast: [text: string, bad?: boolean]
  updateToken: [value: string]
}>()

const settings = useSettings()
const forms = reactive<Record<string, ProviderFormState>>({})
const clearKey = reactive<Record<string, boolean>>({})
/** 哪些 provider 已在服务端存在；新建但未保存的不能调用 /probe（后端会 404）。 */
const persisted = reactive<Record<string, boolean>>({})
const expanded = ref<string | null>(null)
const newName = ref('')
const localError = ref('')
const tokenDraft = ref('')

function syncForms(): void {
  for (const provider of settings.providers.value) {
    if (!forms[provider.name]) forms[provider.name] = formFromProvider(provider)
    persisted[provider.name] = true
  }
  if (!expanded.value) expanded.value = settings.providers.value[0]?.name ?? null
}

onMounted(async () => {
  tokenDraft.value = props.authToken ?? ''
  await settings.load()
  syncForms()
})

async function applyToken(): Promise<void> {
  // 父组件同步写入 api token 并重连 SSE；随后重拉设置列表验证是否生效。
  emit('updateToken', tokenDraft.value)
  await settings.load()
  syncForms()
  emit('toast', tokenDraft.value.trim() ? '认证 token 已更新' : '已清除认证 token')
}

/** 模板里取表单：展开的卡片一定已有表单，避免到处写非空断言。 */
function form(name: string): ProviderFormState {
  return forms[name] as ProviderFormState
}

/** 默认模型下拉只列已保存的 provider：未保存占位项调用 setDefault 会 400。 */
const persistedProviders = computed(() =>
  settings.providers.value.filter((item) => persisted[item.name]),
)

function hasMaskedHeaders(provider: ProviderSettings): boolean {
  return maskedHeaderKeys(provider.extra_headers).length > 0
}

function keyLabel(provider: ProviderSettings): string {
  if (provider.key_source === 'env') return `环境变量 ${provider.api_key_env}`
  if (provider.key_source === 'keyring') return '系统凭据库'
  if (provider.key_source === 'file') return '本地文件（明文）'
  return '未设置'
}

function keyPlaceholder(provider: ProviderSettings): string {
  if (provider.key_source === 'env') return '已由环境变量提供，留空即不覆盖'
  if (provider.key_source === 'keyring') return '已存入系统凭据库；留空表示不修改'
  if (provider.key_source === 'file') return '已存在本地文件；留空表示不修改'
  return '粘贴 API Key（存入系统凭据库）'
}

function toggle(name: string): void {
  expanded.value = expanded.value === name ? null : name
}

async function onDefault(event: Event): Promise<void> {
  const name = (event.target as HTMLSelectElement).value
  if (await settings.setDefault(name)) {
    emit('changed')
    emit('toast', `默认模型已切换到 ${name}`)
  }
}

function addProvider(): void {
  localError.value = ''
  const name = newName.value.trim()
  if (!/^[A-Za-z0-9_-]+$/.test(name)) {
    localError.value = '名称只允许字母、数字、下划线与连字符'
    return
  }
  if (forms[name]) {
    localError.value = `provider ${name} 已存在`
    return
  }
  forms[name] = emptyForm()
  clearKey[name] = false
  persisted[name] = false
  // 占位条目：保存成功后服务端返回的真实数据会替换它
  settings.providers.value.push({
    name,
    kind: 'openai_compat',
    model: '',
    base_url: null,
    api_key_env: 'OPENAI_API_KEY',
    key_set: false,
    key_source: 'none',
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
    origin: 'local',
    removable: true,
    is_default: false,
  })
  expanded.value = name
  newName.value = ''
}

function buildDraft(provider: ProviderSettings): ProviderDraft | null {
  localError.value = ''
  try {
    const current = form(provider.name)
    const invalid = validateProviderForm(current.kind, current.model, current.baseUrl)
    if (invalid) {
      localError.value = invalid
      return null
    }
    // 只提交差异：全量提交会把所有字段固化进覆盖层，之后改 llm.yaml 就不生效
    return diffFromForm(provider, current, { clearKey: clearKey[provider.name] === true })
  } catch (caught) {
    localError.value = (caught as Error).message
    return null
  }
}

async function onProbe(provider: ProviderSettings): Promise<void> {
  if (!persisted[provider.name]) {
    emit('toast', '新建 provider 请先保存，再测试连接', true)
    return
  }
  const draft = buildDraft(provider)
  if (!draft) return
  // 用当前表单的差异去探：未改动字段由后端补已保存的值，草稿不落盘
  await settings.probe(provider.name, draft)
}

async function onSave(provider: ProviderSettings): Promise<void> {
  const draft = buildDraft(provider)
  if (!draft) return
  if (Object.keys(draft).length === 0) {
    emit('toast', `${provider.name} 没有改动`)
    return
  }
  if (await settings.saveProvider(provider.name, draft)) {
    forms[provider.name] = formFromProvider(
      settings.providers.value.find((item) => item.name === provider.name) ?? provider,
    )
    clearKey[provider.name] = false
    persisted[provider.name] = true
    emit('changed')
    emit('toast', `${provider.name} 已保存，下一条消息按新配置新开会话`)
  }
}

async function onDelete(provider: ProviderSettings): Promise<void> {
  const confirmed = window.confirm(
    `删除 provider ${provider.name}？本地覆盖与已存密钥都会清除，不可恢复。`,
  )
  if (!confirmed) return
  if (!persisted[provider.name]) {
    // 仅存在于本地表单的未保存占位项：不调服务端（会 400 且留下删不掉的卡片）。
    delete forms[provider.name]
    delete clearKey[provider.name]
    delete persisted[provider.name]
    const index = settings.providers.value.findIndex((item) => item.name === provider.name)
    if (index !== -1) settings.providers.value.splice(index, 1)
    if (expanded.value === provider.name) expanded.value = null
    emit('toast', `已移除未保存的 provider ${provider.name}`)
    return
  }
  if (await settings.deleteProvider(provider.name)) {
    delete forms[provider.name]
    delete clearKey[provider.name]
    delete persisted[provider.name]
    emit('changed')
    emit('toast', `${provider.name} 已删除`)
  }
}

function probeOf(name: string) {
  return settings.probeResults.value[name]
}
</script>

<template>
  <div
    class="modal"
    role="dialog"
    aria-modal="true"
    aria-label="模型设置"
    @click.self="emit('close')"
    @keydown.esc="emit('close')"
  >
    <div class="modal-card settings-card">
      <header class="settings-head">
        <div>
          <h3>模型设置</h3>
          <p class="settings-note">
            API Key 存入系统凭据库（Windows 凭据管理器 / macOS 钥匙串 / Linux SecretService），
            不进版本库、不回显；同名环境变量优先。凭据库不可用时才降级到本地文件
            <code>config/llm.local.yaml</code>（已 gitignore，明文）。改完即生效，只影响之后新开的会话。
          </p>
        </div>
        <button class="ghost" @click="emit('close')">关闭</button>
      </header>

      <section class="settings-auth" aria-label="访问认证">
        <label class="field">
          <span>访问 token（服务端 SWITCHBOARD_TOKEN；仅本机回环可留空）</span>
          <input
            v-model="tokenDraft"
            type="password"
            autocomplete="off"
            placeholder="Bearer token，仅保存在本浏览器 localStorage"
          />
        </label>
        <button class="ghost" @click="applyToken">应用 token</button>
      </section>

      <div class="settings-toolbar">
        <label class="field">
          <span>默认模型</span>
          <select :value="settings.defaultProvider.value" @change="onDefault">
            <option v-for="item in persistedProviders" :key="item.name" :value="item.name">
              {{ item.name }}{{ item.key_set ? '' : '（未设置 key）' }}
            </option>
          </select>
        </label>
        <label class="field">
          <span>新增</span>
          <input v-model="newName" placeholder="provider 名，如 my-gateway" @keyup.enter="addProvider" />
        </label>
        <button class="ghost" @click="addProvider">添加</button>
      </div>

      <p v-if="settings.error.value" class="settings-error">{{ settings.error.value }}</p>
      <p v-if="localError" class="settings-error">{{ localError }}</p>

      <p v-if="settings.loading.value" class="settings-note">读取中…</p>

      <div class="settings-list">
        <section v-for="item in settings.providers.value" :key="item.name" class="settings-item">
          <button class="settings-item-head" @click="toggle(item.name)">
            <span class="settings-name">{{ item.name }}</span>
            <span class="settings-kind">{{ item.kind }}</span>
            <span class="chip" :class="item.key_set ? 'chip-ok' : ''">
              {{ keyLabel(item) }}
            </span>
            <span v-if="item.is_default" class="settings-tag">默认</span>
            <span v-if="item.origin !== 'base'" class="settings-tag">本地覆盖</span>
            <span class="settings-caret">{{ expanded === item.name ? '▾' : '▸' }}</span>
          </button>

          <div v-if="expanded === item.name && forms[item.name]" class="settings-body">
            <div class="settings-grid">
              <label>
                <span>kind</span>
                <select v-model="form(item.name).kind">
                  <option value="openai_compat">openai_compat（OpenAI 兼容）</option>
                  <option value="anthropic">anthropic（原生协议）</option>
                </select>
              </label>
              <label>
                <span>model</span>
                <input v-model="form(item.name).model" placeholder="deepseek-chat" />
              </label>
              <label class="wide">
                <span>Base URL（含版本段，不含 /chat/completions）</span>
                <input v-model="form(item.name).baseUrl" placeholder="https://api.example.com/v1" />
              </label>
              <label>
                <span>密钥环境变量名</span>
                <input v-model="form(item.name).apiKeyEnv" placeholder="DEEPSEEK_API_KEY" />
              </label>
              <label>
                <span>API Key</span>
                <input
                  v-model="form(item.name).apiKey"
                  type="password"
                  autocomplete="off"
                  :placeholder="keyPlaceholder(item)"
                />
              </label>
            </div>

            <div class="settings-grid">
              <label>
                <span>max_tokens</span>
                <input v-model="form(item.name).maxTokens" inputmode="numeric" />
              </label>
              <label>
                <span>temperature（留空＝不发送）</span>
                <input v-model="form(item.name).temperature" inputmode="decimal" placeholder="例如 0.3" />
              </label>
              <label>
                <span>timeout_s</span>
                <input v-model="form(item.name).timeoutS" inputmode="decimal" />
              </label>
              <label>
                <span>max_tokens 字段名</span>
                <select v-model="form(item.name).maxTokensField">
                  <option value="max_tokens">max_tokens</option>
                  <option value="max_completion_tokens">max_completion_tokens</option>
                </select>
              </label>
            </div>

            <div class="settings-toggles">
              <label><input v-model="form(item.name).supportsTools" type="checkbox" />支持 tools</label>
              <label>
                <input v-model="form(item.name).supportsToolChoice" type="checkbox" />支持 tool_choice
              </label>
              <label><input v-model="form(item.name).strictTools" type="checkbox" />发送 function.strict</label>
              <label class="settings-inline">
                <span>system 角色</span>
                <select v-model="form(item.name).systemRole">
                  <option value="system">system</option>
                  <option value="user">user（前缀退化）</option>
                </select>
              </label>
            </div>

            <label class="settings-block">
              <span>附加请求头（JSON 对象，可留空）</span>
              <textarea
                v-model="form(item.name).extraHeaders"
                rows="2"
                placeholder='{"X-Title": "switchboard"}'
              ></textarea>
              <span v-if="hasMaskedHeaders(item)" class="settings-note">
                值为 *** 的请求头是服务端掩码占位（不显示明文）：保持不变即不作为字面量 *** 回传；
                如需更换请直接填写新值。
              </span>
            </label>

            <div class="settings-actions">
              <button
                class="ghost"
                :disabled="settings.probing.value === item.name || !persisted[item.name]"
                :title="persisted[item.name] ? '' : '新建 provider 请先保存，再测试连接'"
                @click="onProbe(item)"
              >
                {{ settings.probing.value === item.name ? '测试中…' : '测试连接' }}
              </button>
              <button :disabled="settings.busy.value === item.name" @click="onSave(item)">保存</button>
              <label
                v-if="item.key_source === 'keyring' || item.key_source === 'file'"
                class="settings-inline"
              >
                <input v-model="clearKey[item.name]" type="checkbox" />清除已存密钥
              </label>
              <button
                v-if="item.removable"
                class="ghost settings-danger"
                :disabled="settings.busy.value === item.name"
                @click="onDelete(item)"
              >
                删除
              </button>
            </div>

            <p
              v-if="probeOf(item.name)"
              class="settings-probe"
              :class="{ bad: !probeOf(item.name)!.ok }"
            >
              <template v-if="probeOf(item.name)!.ok">
                连通：{{ probeOf(item.name)!.model || item.model }} ·
                {{ probeOf(item.name)!.latency_ms }} ms
                <template v-if="probeOf(item.name)!.tools_sent"> · 已发送 tools</template>
                <template v-if="probeOf(item.name)!.reply">
                  · 回复「{{ probeOf(item.name)!.reply }}」
                </template>
              </template>
              <template v-else>探测失败：{{ probeOf(item.name)!.error }}</template>
            </p>
          </div>
        </section>
      </div>
    </div>
  </div>
</template>
