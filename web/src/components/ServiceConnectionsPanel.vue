<script setup lang="ts">
/**
 * 服务连接面板（阶段 1）
 *
 * 四个分类：文字模型 / 语音识别 / 语音合成 / 生图。
 * 每类可增删改、设默认、测试连通性；语音合成分类下可浏览内置音色并试听。
 *
 * 文字模型额外支持：从上游拉取模型列表、按模型查价自动填入、切换币种按汇率换算。
 * 本面板读写同一份服务连接文件，文字模型的改动会同步刷新 Provider Store。
 */
import { computed, onMounted, reactive, ref } from 'vue'
import {
  fetchModelPricing,
  fetchModelsByCred,
  fetchProviderModels,
  listVoices,
  previewVoice,
  testServiceConnection,
  testServiceConnectionByCred,
} from '@/services/api'
import { getRates, convertCurrency } from '@/utils/exchange'
import { useConnectionsStore } from '@/stores/connections'
import { useProviderStore } from '@/stores/provider'
import NumberStepper from './NumberStepper.vue'
import type {
  ApiProtocol,
  AsrEndpointVariant,
  ConnectionTestResult,
  ServiceAuthMode,
  ServiceCategory,
  ServiceConnectionFormData,
  ServiceConnectionItem,
  TtsGeneration,
  VoiceItem,
} from '@/types/api'

const connectionsStore = useConnectionsStore()
const providerStore = useProviderStore()

/* ----------------------------- 分类 ----------------------------- */

const categories: Array<{ key: ServiceCategory; label: string; hint: string }> = [
  { key: 'text', label: '文字模型', hint: '角色发言与指挥家使用的语言模型' },
  { key: 'asr', label: '语音识别', hint: '用户语音输入转文字' },
  { key: 'tts', label: '语音合成', hint: '角色发言的语音播报与音色试听' },
  { key: 'image', label: '生图', hint: '角色立绘与场景背景生成' },
]

const activeCategory = ref<ServiceCategory>('text')

function categoryLabel(key: ServiceCategory): string {
  return categories.find((c) => c.key === key)?.label ?? key
}

const activeItems = computed(() => connectionsStore.byCategory(activeCategory.value))
const activeDefault = computed(() => connectionsStore.defaultOf(activeCategory.value))

/* ----------------------------- 表单 ----------------------------- */

const editing = ref<null | 'new' | string>(null)
const saving = ref(false)
const formError = ref('')
const formTest = ref<{ running: boolean; result: ConnectionTestResult | null }>({
  running: false,
  result: null,
})

const protocolOptions: Array<{ value: ApiProtocol; label: string; baseUrl: string }> = [
  { value: 'openai', label: 'OpenAI 兼容', baseUrl: 'https://api.deepseek.com/v1' },
  { value: 'openai-responses', label: 'OpenAI Responses', baseUrl: 'https://api.openai.com/v1' },
  { value: 'anthropic', label: 'Anthropic', baseUrl: 'https://api.anthropic.com' },
  { value: 'gemini', label: 'Google Gemini', baseUrl: 'https://generativelanguage.googleapis.com' },
]

const generationOptions: Array<{ value: TtsGeneration; label: string }> = [
  { value: '3.0', label: '3.0（推荐，音色更丰富）' },
  { value: '2.0', label: '2.0（兼容旧音色）' },
]

const endpointVariantOptions: Array<{ value: AsrEndpointVariant; label: string }> = [
  { value: 'bigmodel_async', label: '二遍识别版（推荐）' },
  { value: 'bigmodel', label: '双向流式版' },
  { value: 'bigmodel_nostream', label: '非流式版' },
]

const form = reactive({
  name: '',
  baseUrl: '',
  model: '',
  apiKey: '',
  /* 文字模型 */
  protocol: 'openai' as ApiProtocol,
  contextWindow: 256000,
  compressionRatio: 0.8,
  currency: 'CNY',
  inputPerMTok: 0,
  outputPerMTok: 0,
  cacheHitEnabled: true,
  cacheHitPerMTok: 0,
  cacheWriteEnabled: false,
  cacheWritePerMTok: 0,
  thinkingConfig: '',
  /* 语音合成 */
  generation: '3.0' as TtsGeneration,
  resourceId: 'seed-tts-2.0',
  /* 语音合成 / 识别共用 */
  authMode: 'apiKey' as ServiceAuthMode,
  appId: '',
  accessToken: '',
  /* 语音识别 */
  endpointVariant: 'bigmodel_async' as AsrEndpointVariant,
})

/** 分类默认值（新增/切换分类时重置） */
function resetForm(category: ServiceCategory) {
  Object.assign(form, {
    name: '',
    baseUrl: '',
    model: '',
    apiKey: '',
    protocol: 'openai',
    contextWindow: 256000,
    compressionRatio: 0.8,
    currency: 'CNY',
    inputPerMTok: 0,
    outputPerMTok: 0,
    cacheHitEnabled: true,
    cacheHitPerMTok: 0,
    cacheWriteEnabled: false,
    cacheWritePerMTok: 0,
    thinkingConfig: '',
    generation: '3.0',
    resourceId: 'seed-tts-2.0',
    authMode: 'apiKey',
    appId: '',
    accessToken: '',
    endpointVariant: 'bigmodel_async',
  })
  if (category === 'text') {
    form.baseUrl = 'https://api.deepseek.com/v1'
  } else if (category === 'tts') {
    form.baseUrl = 'https://voice.cn-beijing.volces.com'
  } else if (category === 'asr') {
    form.baseUrl = 'wss://openspeech.bytedance.com'
    form.resourceId = 'volc.seedasr.sauc.duration'
  } else {
    form.baseUrl = 'https://ark.cn-beijing.volces.com'
    form.model = 'doubao-seedream-5-5-261028'
  }
}

function startNew() {
  editing.value = 'new'
  formError.value = ''
  formTest.value = { running: false, result: null }
  resetForm(activeCategory.value)
  resetModelPicker()
}

function resetModelPicker() {
  modelsList.value = []
  modelsError.value = ''
  modelsDropdownOpen.value = false
  prevCurrency.value = form.currency
}

function startEdit(item: ServiceConnectionItem) {
  editing.value = item.id
  formError.value = ''
  formTest.value = { running: false, result: null }
  resetForm(item.category)
  Object.assign(form, {
    name: item.name,
    baseUrl: item.baseUrl,
    model: item.model,
    apiKey: '',
    contextWindow: item.contextWindow ?? 256000,
    compressionRatio: item.compressionRatio ?? 0.8,
    protocol: item.protocol ?? 'openai',
    generation: item.generation ?? '3.0',
    resourceId: item.resourceId ?? (item.category === 'asr' ? 'volc.seedasr.sauc.duration' : 'seed-tts-2.0'),
    authMode: item.authMode ?? 'apiKey',
    appId: item.appId ?? '',
    accessToken: '',
    endpointVariant: item.endpointVariant ?? 'bigmodel_async',
    thinkingConfig: item.thinkingConfig ? JSON.stringify(item.thinkingConfig, null, 2) : '',
  })
  if (item.pricing) {
    Object.assign(form, {
      currency: item.pricing.currency,
      inputPerMTok: item.pricing.inputPerMTok,
      outputPerMTok: item.pricing.outputPerMTok,
      cacheHitEnabled: item.pricing.cacheHitEnabled,
      cacheHitPerMTok: item.pricing.cacheHitPerMTok,
      cacheWriteEnabled: item.pricing.cacheWriteEnabled,
      cacheWritePerMTok: item.pricing.cacheWritePerMTok,
    })
  }
  resetModelPicker()
}

function cancelEdit() {
  editing.value = null
  formError.value = ''
  formTest.value = { running: false, result: null }
}

/** 合成代际切换：地址仍指向另一代官方域名时自动跟随 */
function onGenerationChange() {
  const defaults = ['https://voice.cn-beijing.volces.com', 'https://openspeech.bytedance.com']
  if (!form.baseUrl.trim() || defaults.includes(form.baseUrl)) {
    form.baseUrl =
      form.generation === '2.0'
        ? 'https://openspeech.bytedance.com'
        : 'https://voice.cn-beijing.volces.com'
  }
  if (form.generation === '2.0' && form.resourceId === 'seed-tts-2.0') {
    form.resourceId = 'seed-tts-2.0'
  }
  voiceGeneration.value = form.generation
  void loadVoicesForGeneration(form.generation)
}

/** 协议切换：地址仍是某协议默认值时跟随 */
function onProtocolChange() {
  const isDefault =
    !form.baseUrl.trim() || protocolOptions.some((o) => o.baseUrl === form.baseUrl)
  if (isDefault) {
    form.baseUrl = protocolOptions.find((o) => o.value === form.protocol)?.baseUrl ?? form.baseUrl
  }
}

/* ------------------- 文字模型：模型列表 / 查价 / 币种换算 ------------------- */

const modelsLoading = ref(false)
const modelsList = ref<string[]>([])
const modelsError = ref('')
const modelsDropdownOpen = ref(false)
const pricingLoading = ref(false)
/** 记录货币切换前的旧值，供换算用 */
const prevCurrency = ref(form.currency)

const filteredModels = computed(() => {
  const q = form.model.trim().toLowerCase()
  if (!q) return modelsList.value
  return modelsList.value.filter((m) => m.toLowerCase().includes(q))
})

/** 拉取模型列表：编辑态用已保存 id，新增态用表单临时凭证 */
async function loadModels() {
  modelsError.value = ''
  if (editing.value === 'new') {
    if (!form.baseUrl.trim()) {
      modelsError.value = '请先填写接入地址'
      return
    }
    if (!form.apiKey.trim()) {
      modelsError.value = '请先填写 API Key'
      return
    }
  }
  modelsLoading.value = true
  try {
    const res =
      typeof editing.value === 'string' && editing.value !== 'new'
        ? await fetchProviderModels(editing.value)
        : await fetchModelsByCred(
            form.baseUrl.trim(),
            form.apiKey.trim(),
            form.protocol,
          )
    modelsList.value = res.models
    if (res.models.length === 0) modelsError.value = '上游未返回任何模型'
  } catch (e) {
    modelsError.value = (e as Error).message
    modelsList.value = []
  } finally {
    modelsLoading.value = false
  }
}

/** 选中模型并自动查价填入（查不到静默跳过，用户可手填） */
function pickModel(m: string) {
  form.model = m
  modelsDropdownOpen.value = false
  void autofillPricing(m)
}

async function autofillPricing(modelId: string) {
  pricingLoading.value = true
  try {
    const res = await fetchModelPricing(modelId)
    if (!res.found || !res.pricing) return
    const p = res.pricing
    form.currency = 'USD'
    prevCurrency.value = 'USD'
    form.inputPerMTok = p.inputPerMTok
    form.outputPerMTok = p.outputPerMTok
    if (p.hasCacheHit) {
      form.cacheHitEnabled = true
      form.cacheHitPerMTok = p.cacheHitPerMTok
    }
    if (p.hasCacheWrite) {
      form.cacheWriteEnabled = true
      form.cacheWritePerMTok = p.cacheWritePerMTok
    }
  } catch {
    // 查价失败不报错，价格表单保持现状
  } finally {
    pricingLoading.value = false
  }
}

function round4p(n: number): number {
  return Math.round(n * 10000) / 10000
}

/** 货币切换：按汇率把四个价格从旧货币换算到新货币 */
async function onCurrencyChange() {
  const from = prevCurrency.value
  const to = form.currency
  if (from === to) return
  prevCurrency.value = to
  const rates = await getRates()
  form.inputPerMTok = round4p(convertCurrency(form.inputPerMTok, rates, from, to))
  form.outputPerMTok = round4p(convertCurrency(form.outputPerMTok, rates, from, to))
  form.cacheHitPerMTok = round4p(convertCurrency(form.cacheHitPerMTok, rates, from, to))
  form.cacheWritePerMTok = round4p(convertCurrency(form.cacheWritePerMTok, rates, from, to))
}

/** 表单 → 提交载荷（只带当前分类相关的字段） */
function buildPayload(): ServiceConnectionFormData {
  const category = activeCategory.value
  const payload: ServiceConnectionFormData = {
    category,
    name: form.name.trim(),
    baseUrl: form.baseUrl.trim(),
  }
  if (form.apiKey.trim()) payload.apiKey = form.apiKey.trim()
  if (form.model.trim()) payload.model = form.model.trim()

  if (category === 'text') {
    payload.protocol = form.protocol
    payload.contextWindow = Number(form.contextWindow) || 256000
    payload.compressionRatio = Number(form.compressionRatio) || 0.8
    payload.pricing = {
      currency: form.currency,
      inputPerMTok: Number(form.inputPerMTok) || 0,
      outputPerMTok: Number(form.outputPerMTok) || 0,
      cacheHitEnabled: form.cacheHitEnabled,
      cacheHitPerMTok: Number(form.cacheHitPerMTok) || 0,
      cacheWriteEnabled: form.cacheWriteEnabled,
      cacheWritePerMTok: Number(form.cacheWritePerMTok) || 0,
    }
    const tc = form.thinkingConfig.trim()
    if (tc) {
      try {
        const parsed = JSON.parse(tc) as unknown
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
          payload.thinkingConfig = parsed as Record<string, unknown>
        }
      } catch {
        // 交由 validateForm 报错
      }
    } else if (editing.value !== 'new') {
      payload.thinkingConfig = null
    }
  } else if (category === 'tts') {
    payload.generation = form.generation
    payload.resourceId = form.resourceId.trim()
    payload.authMode = form.authMode
    if (form.authMode === 'appAccess') {
      payload.appId = form.appId.trim()
      if (form.accessToken.trim()) payload.accessToken = form.accessToken.trim()
    }
  } else if (category === 'asr') {
    payload.resourceId = form.resourceId.trim()
    payload.endpointVariant = form.endpointVariant
    payload.authMode = form.authMode
    if (form.authMode === 'appAccess') {
      payload.appId = form.appId.trim()
      if (form.accessToken.trim()) payload.accessToken = form.accessToken.trim()
    }
  }
  return payload
}

function validateForm(): string {
  if (!form.name.trim()) return '请填写名称'
  if (!form.baseUrl.trim()) return '请填写接入地址'
  if (activeCategory.value === 'text' && !form.model.trim()) return '请填写模型标识'
  const isNew = editing.value === 'new'
  if (activeCategory.value === 'text' || activeCategory.value === 'image') {
    if (isNew && !form.apiKey.trim()) return '新增时必须填写密钥'
  } else if (form.authMode === 'appAccess') {
    if (!form.appId.trim()) return '请填写应用标识'
    if (isNew && !form.accessToken.trim()) return '新增时必须填写访问令牌'
  } else if (isNew && !form.apiKey.trim()) {
    return '新增时必须填写密钥'
  }
  if (activeCategory.value === 'text' && form.thinkingConfig.trim()) {
    try {
      const parsed = JSON.parse(form.thinkingConfig) as unknown
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        return '思考配置必须是 JSON 对象'
      }
    } catch {
      return '思考配置 JSON 格式错误'
    }
  }
  const ratio = Number(form.compressionRatio)
  if (activeCategory.value === 'text' && (!ratio || ratio <= 0 || ratio > 1)) {
    return '压缩触发比例需在 0 到 1 之间'
  }
  return ''
}

async function save() {
  formError.value = validateForm()
  if (formError.value) return
  saving.value = true
  try {
    const payload = buildPayload()
    if (editing.value === 'new') {
      await connectionsStore.create(payload)
    } else if (editing.value) {
      await connectionsStore.update(editing.value, payload)
    }
    if (activeCategory.value === 'text') await providerStore.load()
    editing.value = null
    syncVoiceGeneration()
  } catch (e) {
    formError.value = (e as Error).message
  } finally {
    saving.value = false
  }
}

async function remove(item: ServiceConnectionItem) {
  if (!confirm(`确定删除「${item.name}」？`)) return
  try {
    await connectionsStore.remove(item.id)
    if (activeCategory.value === 'text') await providerStore.load()
  } catch (e) {
    formError.value = (e as Error).message
  }
}

async function setDefault(item: ServiceConnectionItem) {
  try {
    await connectionsStore.setDefault(item.id)
    if (activeCategory.value === 'text') await providerStore.load()
  } catch (e) {
    formError.value = (e as Error).message
  }
}

/* ----------------------------- 测试 ----------------------------- */

const testState = reactive<Record<string, { running: boolean; result: ConnectionTestResult | null }>>({})

function testStateOf(id: string) {
  if (!testState[id]) testState[id] = { running: false, result: null }
  return testState[id]
}

async function testSaved(item: ServiceConnectionItem) {
  const state = testStateOf(item.id)
  state.running = true
  state.result = null
  try {
    state.result = await testServiceConnection(item.id, {
      ...(item.category === 'tts' ? { voiceId: currentVoiceId(item.generation) } : {}),
    })
  } catch (e) {
    state.result = {
      ok: false,
      category: item.category,
      detail: (e as Error).message,
      latencyMs: 0,
    }
  } finally {
    state.running = false
  }
}

/** 表单内测试：已保存且未填新密钥 → 用已保存凭证；否则用临时凭证 */
async function testForm() {
  formError.value = validateForm()
  if (formError.value) return
  formTest.value = { running: true, result: null }
  try {
    if (typeof editing.value === 'string' && editing.value !== 'new' && !form.apiKey.trim() && !form.accessToken.trim()) {
      formTest.value.result = await testServiceConnection(editing.value, {
        ...(activeCategory.value === 'tts' ? { voiceId: currentVoiceId(form.generation) } : {}),
      })
    } else {
      formTest.value.result = await testServiceConnectionByCred({
        ...buildPayload(),
        ...(activeCategory.value === 'tts' ? { voiceId: currentVoiceId(form.generation) } : {}),
      })
    }
  } catch (e) {
    formTest.value.result = {
      ok: false,
      category: activeCategory.value,
      detail: (e as Error).message,
      latencyMs: 0,
    }
  } finally {
    formTest.value.running = false
  }
}

/* ----------------------------- 音色目录与试听 ----------------------------- */

const voices = ref<VoiceItem[]>([])
const voicesLoading = ref(false)
const voicesError = ref('')
const voiceQuery = ref('')
const previewState = reactive<{ voiceId: string; running: boolean; error: string }>({
  voiceId: '',
  running: false,
  error: '',
})

const filteredVoices = computed(() => {
  const q = voiceQuery.value.trim().toLowerCase()
  const list = voices.value
  if (!q) return list
  return list.filter(
    (v) => v.name.toLowerCase().includes(q) || v.id.toLowerCase().includes(q),
  )
})

async function loadVoicesForGeneration(generation: TtsGeneration) {
  voicesLoading.value = true
  voicesError.value = ''
  try {
    const res = await listVoices(generation)
    voices.value = res.voices
    voiceQuery.value = ''
  } catch (e) {
    voicesError.value = (e as Error).message
    voices.value = []
  } finally {
    voicesLoading.value = false
  }
}

/** 当前可用的合成连接：优先编辑中已保存的连接，其次该类别默认，最后第一条 */
const previewConnection = computed<ServiceConnectionItem | null>(() => {
  const list = connectionsStore.byCategory('tts')
  if (list.length === 0) return null
  if (typeof editing.value === 'string' && editing.value !== 'new') {
    const found = list.find((c) => c.id === editing.value)
    if (found) return found
  }
  const defaultId = connectionsStore.defaultOf('tts')
  return list.find((c) => c.id === defaultId) ?? list[0] ?? null
})

/** 当前正在浏览的音色代际：编辑中的合成连接优先，否则看默认连接的代际 */
const voiceGeneration = ref<TtsGeneration>('3.0')

/** 根据当前合成上下文同步音色代际（用户手动切换后不覆盖） */
function syncVoiceGeneration() {
  if (activeCategory.value !== 'tts') {
    voiceGeneration.value = '3.0'
    return
  }
  if (editing.value !== null) {
    voiceGeneration.value = form.generation
    return
  }
  voiceGeneration.value = previewConnection.value?.generation ?? '3.0'
}

/** 测试用默认音色：两代各固定一个，避免跨代标识误用 */
const DEFAULT_VOICE_BY_GENERATION: Record<TtsGeneration, string> = {
  '3.0': 'multi_female_tuanzi_v3_uranus_bigtts',
  '2.0': 'zh_female_tuanzi_uranus_bigtts',
}

function currentVoiceId(generation: TtsGeneration | undefined): string {
  const gen = generation ?? '3.0'
  const candidates = voices.value.filter((v) =>
    gen === '2.0' ? v.id.startsWith('zh_') : v.id.includes('_v3_'),
  )
  return candidates[0]?.id ?? DEFAULT_VOICE_BY_GENERATION[gen]
}

async function playPreview(voice: VoiceItem) {
  const conn = previewConnection.value
  if (!conn) {
    previewState.error = '请先保存一条语音合成连接，再用连接合成试听'
    return
  }
  previewState.voiceId = voice.id
  previewState.running = true
  previewState.error = ''
  try {
    const res = await previewVoice(conn.id, voice.id)
    const audio = new Audio(`data:${res.mimeType};base64,${res.audioBase64}`)
    await audio.play()
  } catch (e) {
    previewState.error = (e as Error).message
  } finally {
    previewState.running = false
  }
}

/** 切到合成分类时加载当前代际音色 */
async function onCategoryChange(category: ServiceCategory) {
  activeCategory.value = category
  editing.value = null
  formError.value = ''
  formTest.value = { running: false, result: null }
  syncVoiceGeneration()
  if (category === 'tts') await loadVoicesForGeneration(voiceGeneration.value)
}

onMounted(async () => {
  if (!connectionsStore.loaded) await connectionsStore.load()
})

/* ----------------------------- 展示辅助 ----------------------------- */

function authLabel(item: ServiceConnectionItem): string {
  return item.authMode === 'appAccess' ? '应用标识 + 访问令牌' : '密钥'
}

function summaryOf(item: ServiceConnectionItem): string {
  if (item.category === 'text') {
    const pricing = item.pricing
    const price = pricing
      ? ` · ${pricing.currency} ${pricing.inputPerMTok}/${pricing.outputPerMTok} 每百万 token`
      : ''
    return `上下文 ${item.contextWindow ?? 256000} · 压缩触发 ${item.compressionRatio ?? 0.8}${price}`
  }
  if (item.category === 'tts') {
    return `代际 ${item.generation ?? '3.0'} · 资源标识 ${item.resourceId || '—'}`
  }
  if (item.category === 'asr') {
    return `资源标识 ${item.resourceId || '—'} · ${endpointVariantLabel(item.endpointVariant)}`
  }
  return item.model ? `默认模型 ${item.model}` : ''
}

function endpointVariantLabel(variant: AsrEndpointVariant | undefined): string {
  return endpointVariantOptions.find((o) => o.value === variant)?.label ?? '二遍识别版（推荐）'
}
</script>

<template>
  <div class="flex h-full flex-col">
    <!-- 分类切换 -->
    <div class="flex flex-wrap gap-1.5 border-b border-border-subtle px-5 py-3">
      <button
        v-for="c in categories"
        :key="c.key"
        type="button"
        class="rounded-lg px-3 py-1.5 text-xs font-medium transition-colors"
        :class="activeCategory === c.key
          ? 'bg-accent text-white'
          : 'bg-bg-card text-text-dim hover:bg-bg-hover hover:text-text-main'"
        @click="onCategoryChange(c.key)"
      >
        {{ c.label }}
      </button>
    </div>

    <div class="flex-1 overflow-y-auto p-5">
      <p class="mb-3 text-xs text-text-dim">
        {{ categories.find((c) => c.key === activeCategory)?.hint }}
      </p>

      <!-- 列表态 -->
      <template v-if="editing === null">
        <div class="flex flex-col gap-2">
          <div
            v-for="item in activeItems"
            :key="item.id"
            class="rounded-lg border border-border-subtle bg-bg-card p-3"
          >
            <div class="flex items-start justify-between gap-2">
              <div class="min-w-0 flex-1">
                <div class="flex flex-wrap items-center gap-1.5">
                  <span class="truncate text-sm font-medium text-text-main">{{ item.name }}</span>
                  <span
                    v-if="item.id === activeDefault"
                    class="rounded bg-accent px-1.5 py-0.5 text-[10px] font-medium text-white"
                  >默认</span>
                  <span class="rounded bg-bg-hover px-1.5 py-0.5 text-[10px] text-text-dim">
                    {{ categoryLabel(item.category) }}
                  </span>
                  <span
                    v-if="item.category === 'tts' || item.category === 'asr'"
                    class="rounded bg-bg-hover px-1.5 py-0.5 text-[10px] text-text-dim"
                  >{{ authLabel(item) }}</span>
                </div>
                <div class="mt-0.5 truncate text-xs text-text-muted">{{ item.baseUrl || '默认接入地址' }}</div>
                <div class="mt-1 flex flex-wrap items-center gap-x-3 gap-y-0.5 text-xs text-text-dim">
                  <span v-if="item.model">模型: {{ item.model }}</span>
                  <span class="font-mono">{{ item.apiKeyMasked || item.accessTokenMasked || '未填密钥' }}</span>
                  <span v-if="item.appId">应用: {{ item.appId }}</span>
                </div>
                <div class="mt-0.5 text-xs text-text-muted">{{ summaryOf(item) }}</div>

                <!-- 测试结果 -->
                <div
                  v-if="testState[item.id]?.result"
                  class="mt-2 rounded-md px-2 py-1.5 text-xs"
                  :class="testState[item.id]?.result?.ok
                    ? 'bg-green-50 text-ok'
                    : 'bg-red-50 text-danger'"
                >
                  {{ testState[item.id]?.result?.ok ? '✓ ' : '✗ ' }}{{ testState[item.id]?.result?.detail }}
                  <span class="ml-1 text-text-muted">（{{ testState[item.id]?.result?.latencyMs }} ms）</span>
                </div>
              </div>
              <div class="flex shrink-0 flex-wrap items-center justify-end gap-1">
                <button
                  type="button"
                  class="rounded px-2 py-1 text-xs text-text-dim hover:bg-bg-hover hover:text-accent disabled:opacity-40"
                  :disabled="testState[item.id]?.running"
                  @click="testSaved(item)"
                >
                  {{ testState[item.id]?.running ? '测试中…' : '测试' }}
                </button>
                <button
                  v-if="item.id !== activeDefault"
                  type="button"
                  class="rounded px-2 py-1 text-xs text-text-dim hover:bg-bg-hover hover:text-accent"
                  @click="setDefault(item)"
                >
                  设默认
                </button>
                <button
                  type="button"
                  class="rounded px-2 py-1 text-xs text-text-dim hover:bg-bg-hover hover:text-text-main"
                  @click="startEdit(item)"
                >
                  编辑
                </button>
                <button
                  v-if="item.id !== activeDefault"
                  type="button"
                  class="rounded px-2 py-1 text-xs text-text-dim hover:bg-bg-hover hover:text-danger"
                  @click="remove(item)"
                >
                  删除
                </button>
              </div>
            </div>
          </div>
        </div>

        <div v-if="activeItems.length === 0" class="py-8 text-center text-sm text-text-muted">
          还没有{{ categoryLabel(activeCategory) }}连接
        </div>

        <button
          type="button"
          class="mt-3 w-full rounded-lg border border-dashed border-border-subtle py-2 text-sm text-text-dim hover:border-accent hover:text-accent"
          @click="startNew"
        >
          + 新增{{ categoryLabel(activeCategory) }}连接
        </button>

        <!-- 音色目录（仅合成分类） -->
        <section v-if="activeCategory === 'tts'" class="mt-6 border-t border-border-subtle pt-4">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h3 class="text-sm font-semibold text-text-main">音色目录</h3>
              <p class="mt-0.5 text-xs text-text-muted">
                来自官方音色列表的中文音色，按合成代际区分。
                <span v-if="previewConnection">
                  试听使用连接「{{ previewConnection.name }}」。
                </span>
                <span v-else class="text-warn">保存一条语音合成连接后即可试听。</span>
              </p>
            </div>
            <div class="flex items-center gap-1.5">
              <select
                v-model="voiceGeneration"
                class="rounded-md border border-border-subtle bg-white px-2 py-1 text-xs text-text-main outline-none focus:border-accent"
                @change="loadVoicesForGeneration(voiceGeneration)"
              >
                <option v-for="g in generationOptions" :key="g.value" :value="g.value">
                  {{ g.label }}
                </option>
              </select>
              <input
                v-model="voiceQuery"
                type="text"
                placeholder="搜索音色"
                class="w-32 rounded-md border border-border-subtle bg-white px-2 py-1 text-xs text-text-main outline-none focus:border-accent"
              />
            </div>
          </div>

          <div v-if="voicesLoading" class="py-4 text-center text-xs text-text-muted">音色加载中…</div>
          <div v-else-if="voicesError" class="py-4 text-center text-xs text-danger">{{ voicesError }}</div>
          <div v-else class="mt-2 grid grid-cols-1 gap-1.5 sm:grid-cols-2">
            <div
              v-for="v in filteredVoices"
              :key="v.id"
              class="flex items-center justify-between gap-2 rounded-md border border-border-subtle bg-white px-2.5 py-1.5"
            >
              <div class="min-w-0">
                <div class="truncate text-xs font-medium text-text-main">{{ v.name }}</div>
                <div class="truncate text-[11px] text-text-muted">{{ v.scene }} · {{ v.id }}</div>
              </div>
              <button
                type="button"
                class="shrink-0 rounded px-2 py-1 text-xs text-text-dim hover:bg-bg-hover hover:text-accent disabled:opacity-40"
                :disabled="previewState.running || !previewConnection"
                :title="previewConnection ? '用合成连接试听' : '请先保存一条语音合成连接'"
                @click="playPreview(v)"
              >
                {{ previewState.running && previewState.voiceId === v.id ? '合成中…' : '试听' }}
              </button>
            </div>
          </div>
          <p v-if="previewState.error" class="mt-2 text-xs text-danger">{{ previewState.error }}</p>
        </section>
      </template>

      <!-- 编辑/新增态 -->
      <template v-else>
        <div class="flex flex-col gap-3">
          <div class="flex flex-col gap-1">
            <label class="text-xs text-text-dim">名称</label>
            <input
              v-model="form.name"
              type="text"
              :placeholder="`如：${categoryLabel(activeCategory)}主力连接`"
              class="w-full rounded-md border border-border-subtle bg-white px-2.5 py-1.5 text-sm text-text-main outline-none focus:border-accent focus:ring-1 focus:ring-accent"
            />
          </div>

          <!-- 文字模型：协议 -->
          <div v-if="activeCategory === 'text'" class="flex flex-col gap-1">
            <label class="text-xs text-text-dim">API 协议</label>
            <select
              v-model="form.protocol"
              class="w-full rounded-md border border-border-subtle bg-white px-2.5 py-1.5 text-sm text-text-main outline-none focus:border-accent"
              @change="onProtocolChange"
            >
              <option v-for="o in protocolOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
            </select>
          </div>

          <!-- 合成：代际与资源标识 -->
          <template v-if="activeCategory === 'tts'">
            <div class="flex flex-col gap-1">
              <label class="text-xs text-text-dim">接口代际</label>
              <select
                v-model="form.generation"
                class="w-full rounded-md border border-border-subtle bg-white px-2.5 py-1.5 text-sm text-text-main outline-none focus:border-accent"
                @change="onGenerationChange"
              >
                <option v-for="g in generationOptions" :key="g.value" :value="g.value">{{ g.label }}</option>
              </select>
            </div>
            <div class="flex flex-col gap-1">
              <label class="text-xs text-text-dim">资源标识</label>
              <input
                v-model="form.resourceId"
                type="text"
                placeholder="seed-tts-2.0"
                class="w-full rounded-md border border-border-subtle bg-white px-2.5 py-1.5 text-sm text-text-main outline-none focus:border-accent"
              />
              <p class="text-[11px] text-text-muted">2.0 必填，默认 seed-tts-2.0；3.0 不使用该字段。</p>
            </div>
            <div class="flex flex-col gap-1">
              <label class="text-xs text-text-dim">合成模型（可选）</label>
              <input
                v-model="form.model"
                type="text"
                placeholder="doubao-seed-tts-3.0"
                class="w-full rounded-md border border-border-subtle bg-white px-2.5 py-1.5 text-sm text-text-main outline-none focus:border-accent"
              />
            </div>
          </template>

          <!-- 识别：资源标识与端点变体 -->
          <template v-if="activeCategory === 'asr'">
            <div class="flex flex-col gap-1">
              <label class="text-xs text-text-dim">资源标识</label>
              <select
                v-model="form.resourceId"
                class="w-full rounded-md border border-border-subtle bg-white px-2.5 py-1.5 text-sm text-text-main outline-none focus:border-accent"
              >
                <option value="volc.seedasr.sauc.duration">volc.seedasr.sauc.duration（2.0 小时版）</option>
                <option value="volc.seedasr.sauc.concurrent">volc.seedasr.sauc.concurrent（2.0 并发版）</option>
                <option value="volc.bigasr.sauc.duration">volc.bigasr.sauc.duration（1.0 小时版）</option>
                <option value="volc.bigasr.sauc.concurrent">volc.bigasr.sauc.concurrent（1.0 并发版）</option>
              </select>
            </div>
            <div class="flex flex-col gap-1">
              <label class="text-xs text-text-dim">端点变体</label>
              <select
                v-model="form.endpointVariant"
                class="w-full rounded-md border border-border-subtle bg-white px-2.5 py-1.5 text-sm text-text-main outline-none focus:border-accent"
              >
                <option v-for="o in endpointVariantOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
              </select>
            </div>
          </template>

          <!-- 合成/识别：鉴权方式 -->
          <template v-if="activeCategory === 'tts' || activeCategory === 'asr'">
            <div class="flex flex-col gap-1">
              <label class="text-xs text-text-dim">鉴权方式</label>
              <div class="flex gap-1.5">
                <button
                  type="button"
                  class="rounded-md px-2.5 py-1 text-xs"
                  :class="form.authMode === 'apiKey'
                    ? 'bg-accent text-white'
                    : 'bg-bg-card text-text-dim hover:bg-bg-hover'"
                  @click="form.authMode = 'apiKey'"
                >
                  密钥
                </button>
                <button
                  type="button"
                  class="rounded-md px-2.5 py-1 text-xs"
                  :class="form.authMode === 'appAccess'
                    ? 'bg-accent text-white'
                    : 'bg-bg-card text-text-dim hover:bg-bg-hover'"
                  @click="form.authMode = 'appAccess'"
                >
                  应用标识 + 访问令牌
                </button>
              </div>
            </div>
          </template>

          <!-- 密钥 -->
          <div v-if="form.authMode === 'apiKey' || activeCategory === 'text' || activeCategory === 'image'" class="flex flex-col gap-1">
            <label class="text-xs text-text-dim">
              {{ activeCategory === 'image' ? '方舟 API Key' : 'API Key' }}
            </label>
            <input
              v-model="form.apiKey"
              type="password"
              :placeholder="editing === 'new' ? '必填' : '留空表示不修改'"
              class="w-full rounded-md border border-border-subtle bg-white px-2.5 py-1.5 text-sm text-text-main outline-none focus:border-accent focus:ring-1 focus:ring-accent"
            />
            <p v-if="activeCategory === 'image'" class="text-[11px] text-text-muted">
              在
              <a
                href="https://console.volcengine.com/ark/region:ark+cn-beijing/apiKey"
                target="_blank"
                rel="noreferrer"
                class="text-accent hover:underline"
              >方舟控制台 · API Key 管理</a>
              创建（<code>ark-</code> 开头），并确认已开通对应生图模型。
            </p>
            <p v-else-if="activeCategory === 'tts' || activeCategory === 'asr'" class="text-[11px] text-text-muted">
              在
              <a
                href="https://console.volcengine.com/speech/new/setting/apikeys?projectName=default"
                target="_blank"
                rel="noreferrer"
                class="text-accent hover:underline"
              >豆包语音控制台 · API Key</a>
              创建。<strong>语音 Key 与方舟 Ark Key 不通用</strong>，填 Ark Key 会报 401。
            </p>
          </div>

          <!-- 应用标识 + 访问令牌 -->
          <template v-if="form.authMode === 'appAccess' && (activeCategory === 'tts' || activeCategory === 'asr')">
            <div class="flex flex-col gap-1">
              <label class="text-xs text-text-dim">应用标识（App ID）</label>
              <input
                v-model="form.appId"
                type="text"
                placeholder="旧版控制台的 APP ID"
                class="w-full rounded-md border border-border-subtle bg-white px-2.5 py-1.5 text-sm text-text-main outline-none focus:border-accent"
              />
            </div>
            <div class="flex flex-col gap-1">
              <label class="text-xs text-text-dim">访问令牌（Access Token）</label>
              <input
                v-model="form.accessToken"
                type="password"
                :placeholder="editing === 'new' ? '必填' : '留空表示不修改'"
                class="w-full rounded-md border border-border-subtle bg-white px-2.5 py-1.5 text-sm text-text-main outline-none focus:border-accent"
              />
            </div>
          </template>

          <!-- 接入地址 -->
          <div class="flex flex-col gap-1">
            <label class="text-xs text-text-dim">接入地址（可覆盖）</label>
            <input
              v-model="form.baseUrl"
              type="text"
              class="w-full rounded-md border border-border-subtle bg-white px-2.5 py-1.5 text-sm text-text-main outline-none focus:border-accent"
            />
          </div>

          <!-- 文字模型：模型标识（支持手动输入 + 从上游拉取后下拉选择） -->
          <div v-if="activeCategory === 'text' || activeCategory === 'image'" class="flex flex-col gap-1">
            <div class="flex items-center justify-between">
              <label class="text-xs text-text-dim">{{ activeCategory === 'image' ? '默认模型' : '模型标识' }}</label>
              <button
                v-if="activeCategory === 'text'"
                type="button"
                class="flex items-center gap-1 rounded px-1.5 py-0.5 text-xs text-text-dim hover:bg-bg-hover hover:text-accent disabled:opacity-50"
                :disabled="modelsLoading"
                @click="loadModels"
              >
                <svg
                  v-if="modelsLoading"
                  class="animate-spin"
                  width="11"
                  height="11"
                  viewBox="0 0 16 16"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="2"
                >
                  <path d="M8 2a6 6 0 1 0 6 6" stroke-linecap="round" />
                </svg>
                {{ modelsLoading ? '获取中…' : '获取列表' }}
              </button>
            </div>
            <div v-if="activeCategory === 'text'" class="relative">
              <input
                v-model="form.model"
                type="text"
                placeholder="deepseek-v4-flash"
                class="w-full rounded-md border border-border-subtle bg-white px-2.5 py-1.5 text-sm text-text-main outline-none focus:border-accent"
                @focus="modelsDropdownOpen = modelsList.length > 0"
                @blur="modelsDropdownOpen = false"
              />
              <ul
                v-if="modelsDropdownOpen && filteredModels.length"
                class="absolute z-10 mt-1 max-h-52 w-full overflow-y-auto rounded-md border border-border-subtle bg-white py-1 shadow-lg"
              >
                <li
                  v-for="m in filteredModels"
                  :key="m"
                  class="cursor-pointer truncate px-2.5 py-1.5 text-sm text-text-main hover:bg-bg-hover"
                  @mousedown.prevent="pickModel(m)"
                >
                  {{ m }}
                </li>
              </ul>
            </div>
            <input
              v-else
              v-model="form.model"
              type="text"
              placeholder="doubao-seedream-5-5-261028"
              class="w-full rounded-md border border-border-subtle bg-white px-2.5 py-1.5 text-sm text-text-main outline-none focus:border-accent"
            />
            <span v-if="activeCategory === 'text' && modelsError" class="text-xs text-danger">{{ modelsError }}</span>
            <span v-else-if="activeCategory === 'text' && modelsList.length" class="text-xs text-text-muted">
              已获取 {{ modelsList.length }} 个模型，可从下拉选择或手动输入
            </span>
            <p v-if="activeCategory === 'image'" class="text-[11px] text-text-muted">
              必须填控制台里的完整模型 ID（带日期后缀）；只写 doubao-seedream-5-5 会报「模型不存在」。
            </p>
          </div>

          <!-- 文字模型：上下文窗口与压缩比例 -->
          <template v-if="activeCategory === 'text'">
            <div class="grid grid-cols-2 gap-2">
              <div class="flex flex-col gap-1">
                <label class="text-xs text-text-dim">上下文窗口（token）</label>
                <input
                  v-model.number="form.contextWindow"
                  type="number"
                  min="1"
                  class="w-full rounded-md border border-border-subtle bg-white px-2.5 py-1.5 text-sm text-text-main outline-none focus:border-accent"
                />
              </div>
              <div class="flex flex-col gap-1">
                <label class="text-xs text-text-dim">压缩触发比例</label>
                <input
                  v-model.number="form.compressionRatio"
                  type="number"
                  min="0.05"
                  max="1"
                  step="0.05"
                  class="w-full rounded-md border border-border-subtle bg-white px-2.5 py-1.5 text-sm text-text-main outline-none focus:border-accent"
                />
              </div>
            </div>

            <details class="rounded-md border border-border-subtle bg-bg-card px-3 py-2">
              <summary class="cursor-pointer text-xs font-medium text-text-dim">价格与思考配置（可选）</summary>
              <div class="mt-2 grid grid-cols-2 gap-2">
                <label class="flex flex-col gap-1 text-xs text-text-dim">
                  货币
                  <select
                    v-model="form.currency"
                    class="rounded-md border border-border-subtle bg-white px-2 py-1 text-sm text-text-main outline-none focus:border-accent"
                    @change="onCurrencyChange"
                  >
                    <option value="CNY">CNY</option>
                    <option value="USD">USD</option>
                    <option value="EUR">EUR</option>
                  </select>
                </label>
                <label class="flex flex-col gap-1 text-xs text-text-dim">
                  输入单价 / 百万 token
                  <NumberStepper v-model="form.inputPerMTok" :base="0.01" />
                </label>
                <label class="flex flex-col gap-1 text-xs text-text-dim">
                  输出单价 / 百万 token
                  <NumberStepper v-model="form.outputPerMTok" :base="0.01" />
                </label>
                <label class="flex flex-col gap-1 text-xs text-text-dim">
                  缓存命中单价
                  <NumberStepper v-model="form.cacheHitPerMTok" :base="0.001" />
                </label>
              </div>
              <p v-if="pricingLoading" class="mt-1 text-[11px] text-text-muted">正在按模型名查询价格…</p>
              <label class="mt-2 flex flex-col gap-1 text-xs text-text-dim">
                思考配置（原生 JSON）
                <textarea
                  v-model="form.thinkingConfig"
                  rows="2"
                  placeholder='{"reasoning_effort":"high"}'
                  class="w-full resize-y rounded-md border border-border-subtle bg-white px-2 py-1 font-mono text-xs text-text-main outline-none focus:border-accent"
                />
              </label>
            </details>
          </template>

          <!-- 错误与测试结果 -->
          <p v-if="formError" class="rounded-md bg-red-50 px-2 py-1.5 text-xs text-danger">{{ formError }}</p>
          <div
            v-if="formTest.result"
            class="rounded-md px-2 py-1.5 text-xs"
            :class="formTest.result.ok ? 'bg-green-50 text-ok' : 'bg-red-50 text-danger'"
          >
            {{ formTest.result.ok ? '✓ ' : '✗ ' }}{{ formTest.result.detail }}
            <span class="ml-1 text-text-muted">（{{ formTest.result.latencyMs }} ms）</span>
          </div>

          <!-- 操作 -->
          <div class="flex items-center gap-2 pt-1">
            <button
              type="button"
              class="rounded-lg bg-accent px-3 py-1.5 text-sm font-medium text-white hover:bg-accent-hover disabled:opacity-40"
              :disabled="saving"
              @click="save"
            >
              {{ saving ? '保存中…' : '保存' }}
            </button>
            <button
              type="button"
              class="rounded-lg border border-border-subtle px-3 py-1.5 text-sm text-text-dim hover:bg-bg-hover hover:text-text-main disabled:opacity-40"
              :disabled="formTest.running"
              @click="testForm"
            >
              {{ formTest.running ? '测试中…' : '测试连接' }}
            </button>
            <button
              type="button"
              class="rounded-lg px-3 py-1.5 text-sm text-text-dim hover:bg-bg-hover hover:text-text-main"
              @click="cancelEdit"
            >
              取消
            </button>
          </div>

          <!-- 编辑合成连接时：音色试听快捷入口 -->
          <section
            v-if="activeCategory === 'tts' && editing !== 'new'"
            class="mt-2 border-t border-border-subtle pt-3"
          >
            <h3 class="text-xs font-semibold text-text-main">音色试听</h3>
            <p class="mt-0.5 text-[11px] text-text-muted">
              保存后，用这条连接合成一句短文本试听。音色与代际必须匹配（{{ form.generation }}）。
            </p>
            <div class="mt-2 grid grid-cols-1 gap-1.5 sm:grid-cols-2">
              <div
                v-for="v in filteredVoices.slice(0, 8)"
                :key="v.id"
                class="flex items-center justify-between gap-2 rounded-md border border-border-subtle bg-white px-2.5 py-1.5"
              >
                <span class="truncate text-xs text-text-main">{{ v.name }}</span>
                <button
                  type="button"
                  class="shrink-0 rounded px-2 py-1 text-xs text-text-dim hover:bg-bg-hover hover:text-accent disabled:opacity-40"
                  :disabled="previewState.running"
                  @click="playPreview(v)"
                >
                  试听
                </button>
              </div>
            </div>
            <p v-if="previewState.error" class="mt-1 text-xs text-danger">{{ previewState.error }}</p>
          </section>
        </div>
      </template>
    </div>
  </div>
</template>
