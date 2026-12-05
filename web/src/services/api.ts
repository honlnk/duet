/**
 * REST API 封装层（v3 清场后：模型列表、价格汇率、四类服务连接）
 *
 * 同源调用，apiBase 为空串。对应 server/src/duet_langgraph/routes/。
 */
import type {
  ApiProtocol,
  CharacterPreset,
  ConductorChat,
  ConnectionTestResult,
  GameListItem,
  GamePreset,
  GameRoleView,
  ExchangeRatesResponse,
  ModelsResponse,
  PricingResponse,
  ServiceCategory,
  ServiceConnectionFormData,
  ServiceConnectionsResponse,
  TtsGeneration,
  VoicePreviewResponse,
  VoicesResponse,
} from '@/types/api'

const apiBase = ''

/** 从错误响应体里取出可读原因（后端约定 {"error": ...} 或 FastAPI 的 {"detail": ...}） */
function errorMessage(status: number, body: string): string {
  try {
    const parsed = JSON.parse(body) as { error?: unknown; detail?: unknown }
    const reason = parsed.error ?? parsed.detail
    if (typeof reason === 'string' && reason.trim()) return reason
  } catch {
    /* 非 JSON，退回原文 */
  }
  return body ? `请求失败: ${status} ${body}` : `请求失败: ${status}`
}

/** 通用 REST 请求（同源）：非 2xx 抛错，2xx 解析 JSON */
export async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, init)
  if (!res.ok) {
    const body = await res.text().catch(() => '')
    throw new Error(errorMessage(res.status, body))
  }
  return res.json() as Promise<T>
}

/**
 * 拉取模型列表：用已保存连接的凭证（编辑态）。
 * 后端代理调用上游 GET /models，不暴露 apiKey。
 */
export function fetchProviderModels(id: string): Promise<ModelsResponse> {
  return request<ModelsResponse>(`${apiBase}/api/providers/${id}/models`, { method: 'POST' })
}

/**
 * 拉取模型列表：用临时凭证（新增态尚未保存时）。
 * baseUrl / apiKey / protocol 仅在后端内存中使用，不落盘。
 */
export function fetchModelsByCred(
  baseUrl: string,
  apiKey: string,
  protocol: ApiProtocol = 'openai'
): Promise<ModelsResponse> {
  return request<ModelsResponse>(`${apiBase}/api/providers/models`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ baseUrl, apiKey, protocol }),
  })
}

/**
 * 查询模型价格：后端代理 OpenRouter，按 modelId 模糊匹配后返回美元/百万 token 价格。
 * 仅作参考，用户可手动修改。
 */
export function fetchModelPricing(modelId: string): Promise<PricingResponse> {
  return request<PricingResponse>(`${apiBase}/api/pricing/${encodeURIComponent(modelId)}`)
}

/** 获取汇率（各货币对 USD） */
export function fetchExchangeRates(): Promise<ExchangeRatesResponse> {
  return request<ExchangeRatesResponse>(`${apiBase}/api/exchange-rates`)
}

/* --------------------------- 服务连接（四类） --------------------------- */

/** 列出服务连接（可按类别过滤）；密钥打码 */
export function listServiceConnections(
  category?: ServiceCategory,
): Promise<ServiceConnectionsResponse> {
  const qs = category ? `?category=${encodeURIComponent(category)}` : ''
  return request<ServiceConnectionsResponse>(`${apiBase}/api/service-connections${qs}`)
}

/** 新建服务连接 */
export function createServiceConnection(
  data: ServiceConnectionFormData,
): Promise<ServiceConnectionsResponse> {
  return request<ServiceConnectionsResponse>(`${apiBase}/api/service-connections`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  })
}

/** 更新服务连接（密钥/令牌留空表示不修改） */
export function updateServiceConnection(
  id: string,
  data: Partial<ServiceConnectionFormData>,
): Promise<ServiceConnectionsResponse> {
  return request<ServiceConnectionsResponse>(`${apiBase}/api/service-connections/${id}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  })
}

/** 删除服务连接（默认连接不可删） */
export function deleteServiceConnection(id: string): Promise<ServiceConnectionsResponse> {
  return request<ServiceConnectionsResponse>(`${apiBase}/api/service-connections/${id}`, {
    method: 'DELETE',
  })
}

/** 设为该类别默认连接 */
export function setDefaultServiceConnection(id: string): Promise<ServiceConnectionsResponse> {
  return request<ServiceConnectionsResponse>(`${apiBase}/api/service-connections/default/${id}`, {
    method: 'PUT',
  })
}

/** 测试已保存连接的连通性 */
export function testServiceConnection(
  id: string,
  body: { voiceId?: string } = {},
): Promise<ConnectionTestResult> {
  return request<ConnectionTestResult>(`${apiBase}/api/service-connections/${id}/test`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
}

/** 用表单里的临时凭证测试（尚未保存） */
export function testServiceConnectionByCred(
  data: ServiceConnectionFormData & { voiceId?: string },
): Promise<ConnectionTestResult> {
  return request<ConnectionTestResult>(`${apiBase}/api/service-connections/test`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  })
}

/** 获取内置音色目录（按代际） */
export function listVoices(generation: TtsGeneration): Promise<VoicesResponse> {
  return request<VoicesResponse>(
    `${apiBase}/api/voices?generation=${encodeURIComponent(generation)}`
  )
}

/** 用合成连接试听音色（返回整段音频 base64） */
export function previewVoice(
  connectionId: string,
  voiceId: string,
  text?: string,
): Promise<VoicePreviewResponse> {
  return request<VoicePreviewResponse>(
    `${apiBase}/api/service-connections/${connectionId}/preview`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ voiceId, ...(text ? { text } : {}) }),
    }
  )
}

/* --------------------------- 对局与角色库（阶段 5） --------------------------- */

export interface GameCreated {
  gameId: string
}

export function createGame(presetId: string): Promise<GameCreated> {
  return request<GameCreated>('/api/games', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ presetId }),
  })
}

export function rematchGame(gameId: string): Promise<GameCreated> {
  return request<GameCreated>(`/api/games/${gameId}/rematch`, { method: 'POST' })
}

export function listGames(): Promise<{ games: GameListItem[] }> {
  return request<{ games: GameListItem[] }>('/api/games')
}

export function deleteGame(gameId: string): Promise<{ ok: boolean }> {
  return request<{ ok: boolean }>(`/api/games/${gameId}`, { method: 'DELETE' })
}

export function getGameDetail(gameId: string): Promise<Record<string, unknown>> {
  return request<Record<string, unknown>>(`/api/games/${gameId}`)
}

export function getGameRoleView(gameId: string, roleId: string): Promise<GameRoleView> {
  return request<GameRoleView>(`/api/games/${gameId}/roles/${roleId}`)
}

export function listLibraryCharacters(): Promise<{ characters: CharacterPreset[] }> {
  return request<{ characters: CharacterPreset[] }>('/api/library/characters')
}

export function listLibraryPresets(): Promise<{ presets: GamePreset[] }> {
  return request<{ presets: GamePreset[] }>('/api/library/presets')
}

export function getLibraryPreset(presetId: string): Promise<{ preset: GamePreset }> {
  return request<{ preset: GamePreset }>(`/api/library/presets/${presetId}`)
}

export function listConductorChats(gameId?: string): Promise<{ chats: ConductorChat[] }> {
  const qs = gameId ? `?gameId=${encodeURIComponent(gameId)}` : ''
  return request<{ chats: ConductorChat[] }>(`/api/conductor/chats${qs}`)
}

/** 房间通道地址（T-5：唯一实时通道） */
export function buildRoomWsUrl(gameId: string): string {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${proto}//${location.host}/ws/room/${encodeURIComponent(gameId)}`
}
