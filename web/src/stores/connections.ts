/**
 * 服务连接 Store —— 四类（文字模型 / 语音合成 / 语音识别 / 生图）
 *
 * 与 Provider Store 并存：Provider Store 只服务 v2 的文字模型面板，
 * 这里负责阶段 1 的四类连接与按类默认。
 */
import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import {
  createServiceConnection,
  deleteServiceConnection,
  listServiceConnections,
  setDefaultServiceConnection,
  updateServiceConnection,
} from '@/services/api'
import type {
  ServiceCategory,
  ServiceConnectionFormData,
  ServiceConnectionItem,
  ServiceConnectionsResponse,
} from '@/types/api'

export const useConnectionsStore = defineStore('connections', () => {
  const connections = ref<ServiceConnectionItem[]>([])
  const defaults = ref<Record<ServiceCategory, string>>({
    text: '',
    tts: '',
    asr: '',
    image: '',
  })
  const loaded = ref(false)

  function sync(data: ServiceConnectionsResponse) {
    connections.value = data.connections
    defaults.value = data.defaults
    loaded.value = true
  }

  async function load() {
    try {
      sync(await listServiceConnections())
    } catch (e) {
      console.error('[connections] 拉取失败', e)
    }
  }

  async function create(data: ServiceConnectionFormData) {
    sync(await createServiceConnection(data))
  }

  async function update(id: string, data: Partial<ServiceConnectionFormData>) {
    sync(await updateServiceConnection(id, data))
  }

  async function remove(id: string) {
    sync(await deleteServiceConnection(id))
  }

  async function setDefault(id: string) {
    sync(await setDefaultServiceConnection(id))
  }

  /** 某类别的连接列表 */
  function byCategory(category: ServiceCategory): ServiceConnectionItem[] {
    return connections.value.filter((c) => c.category === category)
  }

  /** 某类别默认连接的 id（无则为空串） */
  function defaultOf(category: ServiceCategory): string {
    return defaults.value[category] || ''
  }

  /** 某类别是否有可用连接（决定音色试听入口是否可点） */
  const hasTts = computed(() => connections.value.some((c) => c.category === 'tts'))

  return {
    connections,
    defaults,
    loaded,
    hasTts,
    load,
    create,
    update,
    remove,
    setDefault,
    byCategory,
    defaultOf,
  }
})
