import { ref } from 'vue'
import { api, PROBE_TIMEOUT_MS } from '../api'
import type { ProbeResult, ProviderDraft, ProviderSettings, SettingsResponse } from '../types'

/**
 * 模型厂商设置：列出、保存、删除、设默认、连通性探测。
 *
 * 密钥永远只有「是否已设置 + 来源」两种状态，API 不返回明文；
 * 这里也不缓存用户输入的 key，提交完即丢弃。
 */
export function useSettings() {
  const loading = ref(false)
  const error = ref('')
  const localFile = ref('')
  const defaultProvider = ref('')
  const providers = ref<ProviderSettings[]>([])
  /** 正在保存/删除的 provider 名；用于按钮禁用。 */
  const busy = ref<string | null>(null)
  /** 正在探测的 provider 名。 */
  const probing = ref<string | null>(null)
  const probeResults = ref<Record<string, ProbeResult>>({})

  async function load(): Promise<void> {
    loading.value = true
    error.value = ''
    try {
      const data = await api<SettingsResponse>('/api/settings/providers')
      providers.value = data.providers
      defaultProvider.value = data.default
      localFile.value = data.local_file
    } catch (caught) {
      error.value = (caught as Error).message
    } finally {
      loading.value = false
    }
  }

  async function saveProvider(name: string, draft: ProviderDraft): Promise<boolean> {
    busy.value = name
    error.value = ''
    try {
      await api(`/api/settings/providers/${encodeURIComponent(name)}`, {
        method: 'PUT',
        body: JSON.stringify(draft),
      })
      await load()
      return true
    } catch (caught) {
      error.value = (caught as Error).message
      return false
    } finally {
      busy.value = null
    }
  }

  async function deleteProvider(name: string): Promise<boolean> {
    busy.value = name
    error.value = ''
    try {
      await api(`/api/settings/providers/${encodeURIComponent(name)}`, { method: 'DELETE' })
      await load()
      return true
    } catch (caught) {
      error.value = (caught as Error).message
      return false
    } finally {
      busy.value = null
    }
  }

  async function setDefault(name: string): Promise<boolean> {
    error.value = ''
    try {
      await api('/api/settings/default', {
        method: 'PUT',
        body: JSON.stringify({ name }),
      })
      await load()
      return true
    } catch (caught) {
      error.value = (caught as Error).message
      return false
    }
  }

  /** 探测：带上未保存的草稿，先测再存；失败也是 200 + ok:false。 */
  async function probe(name: string, draft?: ProviderDraft): Promise<void> {
    probing.value = name
    try {
      probeResults.value[name] = await api<ProbeResult>(
        `/api/settings/providers/${encodeURIComponent(name)}/probe`,
        {
          method: 'POST',
          body: JSON.stringify(draft ? { draft } : {}),
          // 服务端探测上限 45s，客户端不能用轮询的 20s 超时提前中止。
          timeoutMs: PROBE_TIMEOUT_MS,
        },
      )
    } catch (caught) {
      probeResults.value[name] = {
        ok: false,
        latency_ms: 0,
        error: (caught as Error).message,
      }
    } finally {
      probing.value = null
    }
  }

  return {
    loading,
    error,
    localFile,
    defaultProvider,
    providers,
    busy,
    probing,
    probeResults,
    load,
    saveProvider,
    deleteProvider,
    setDefault,
    probe,
  }
}
