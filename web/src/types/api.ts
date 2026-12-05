/**
 * 后端 API 契约类型定义（v3 清场后：服务连接、模型列表、价格汇率）
 *
 * 对应 server/src/duet_langgraph/schemas.py 与 routes/ 的数据模型。
 * 房间通道（WebSocket）的消息类型在阶段 5 随协议一起定义。
 */

/* ------------------------------------------------------------------ */
/* 角色配色（前端工具保留项）                                          */
/* ------------------------------------------------------------------ */

/**
 * 预设颜色 key（与前端 CSS 设计 token 一一对应）。
 * 自定义颜色用 hex 字符串，见 CharacterColorValue。
 */
export type CharacterPresetColor = 'blue' | 'pink' | 'green' | 'amber' | 'purple' | 'teal'

/**
 * 角色颜色值：预设 key 或自定义 hex（如 '#ff5533'）。
 * - 预设色走 Tailwind class（text-character-blue 等）
 * - 自定义色走 inline style + CSS 变量（运行时注入，非构建期）
 */
export type CharacterColorValue = CharacterPresetColor | string

/** 前端预设调色板（label 供 UI 展示，key 与 CSS token 对应） */
export const CHARACTER_COLOR_OPTIONS: ReadonlyArray<{ key: CharacterPresetColor; label: string }> = [
  { key: 'blue', label: '蓝色' },
  { key: 'pink', label: '粉色' },
  { key: 'green', label: '绿色' },
  { key: 'amber', label: '琥珀' },
  { key: 'purple', label: '紫色' },
  { key: 'teal', label: '青色' },
]

/** 判断颜色值是否为预设 key */
export function isPresetColor(value: string): value is CharacterPresetColor {
  return CHARACTER_COLOR_OPTIONS.some((option) => option.key === value)
}

/**
 * 角色默认颜色顺序（按 A/B/C... 依次循环分配）。
 * 超出预设数量时从头部循环复用。
 */
export const DEFAULT_CHARACTER_COLORS: CharacterPresetColor[] = [
  'blue',
  'pink',
  'green',
  'amber',
  'purple',
  'teal',
]

/* ------------------------------------------------------------------ */
/* 文字模型连接                                                        */
/* ------------------------------------------------------------------ */

/**
 * 价格配置（Provider 维度）。
 * - 输入、输出为必填基础项；
 * - 缓存命中默认启用（多数 Provider 有该计价维度）；
 * - 缓存写入默认关闭（仅 Anthropic 等少数模型存在该计价维度）。
 */
export interface ProviderPricing {
  /** 货币代码，如 'CNY' | 'USD' */
  currency: string
  /** 输入（缓存未命中）单价，单位：该货币/百万 token */
  inputPerMTok: number
  /** 输出单价 */
  outputPerMTok: number
  /** 是否启用缓存命中计价维度 */
  cacheHitEnabled: boolean
  /** 缓存命中单价 */
  cacheHitPerMTok: number
  /** 是否启用缓存写入计价维度 */
  cacheWriteEnabled: boolean
  /** 缓存写入单价 */
  cacheWritePerMTok: number
}

/**
 * 支持的 API 协议。
 * - openai: OpenAI 兼容（/chat/completions）
 * - openai-responses: OpenAI Responses API（/responses）
 * - anthropic: Anthropic Messages API（Claude）
 * - gemini: Google Gemini API
 */
export type ApiProtocol = 'openai' | 'openai-responses' | 'anthropic' | 'gemini'

/** POST /api/providers/:id/models 或 POST /api/providers/models 的返回 */
export interface ModelsResponse {
  models: string[]
}

/** GET /api/pricing/:modelId 返回 */
export interface PricingResponse {
  found: boolean
  matchedId?: string
  pricing?: {
    inputPerMTok: number
    outputPerMTok: number
    cacheHitPerMTok: number
    cacheWritePerMTok: number
    hasCacheHit: boolean
    hasCacheWrite: boolean
  }
}

/** GET /api/exchange-rates 返回（各货币对 base 的汇率） */
export interface ExchangeRatesResponse {
  base: string
  rates: Record<string, number>
}

/* ------------------------------------------------------------------ */
/* 服务连接（四类：文字模型 / 语音合成 / 语音识别 / 生图）             */
/* ------------------------------------------------------------------ */

/** 服务连接类别 */
export type ServiceCategory = 'text' | 'tts' | 'asr' | 'image'

/** 凭证方式：API Key，或「应用标识 + 访问令牌」（豆包语音旧版控制台） */
export type ServiceAuthMode = 'apiKey' | 'appAccess'

/** 合成代际（两代音色标识不通用） */
export type TtsGeneration = '3.0' | '2.0'

/** 识别端点变体 */
export type AsrEndpointVariant = 'bigmodel_async' | 'bigmodel' | 'bigmodel_nostream'

/**
 * 服务连接列表项。
 * 密钥一律打码；不同类别只出现各自相关字段。
 */
export interface ServiceConnectionItem {
  id: string
  name: string
  category: ServiceCategory
  baseUrl: string
  model: string
  apiKeyMasked: string
  /* 文字模型 */
  protocol?: ApiProtocol
  pricing?: ProviderPricing
  contextWindow?: number
  compressionRatio?: number
  thinkingConfig?: Record<string, unknown>
  /* 语音合成 / 语音识别 */
  authMode?: ServiceAuthMode
  appId?: string
  accessTokenMasked?: string
  resourceId?: string
  generation?: TtsGeneration
  endpointVariant?: AsrEndpointVariant
}

/** 服务连接表单（新建 / 更新）；密钥留空表示不修改 */
export interface ServiceConnectionFormData {
  category: ServiceCategory
  name?: string
  baseUrl?: string
  model?: string
  apiKey?: string
  /* 文字模型 */
  protocol?: ApiProtocol
  pricing?: Partial<ProviderPricing>
  contextWindow?: number
  compressionRatio?: number
  thinkingConfig?: Record<string, unknown> | null
  /* 语音合成 / 语音识别 */
  generation?: TtsGeneration
  resourceId?: string
  authMode?: ServiceAuthMode
  appId?: string
  accessToken?: string
  endpointVariant?: AsrEndpointVariant
}

/** GET /api/service-connections 返回 */
export interface ServiceConnectionsResponse {
  connections: ServiceConnectionItem[]
  defaults: Record<ServiceCategory, string>
}

/** 单个连接测试结果 */
export interface ConnectionTestResult {
  ok: boolean
  category: ServiceCategory
  /** 可读的成功/失败原因 */
  detail: string
  latencyMs: number
  voiceId?: string
  audioBytes?: number
  mimeType?: string
  model?: string
  imageCount?: number
  size?: string
  text?: string
  resourceId?: string
  endpointVariant?: string
}

/** 内置音色目录条目 */
export interface VoiceItem {
  id: string
  name: string
  scene: string
  languages: string
  capabilities: string
  tags: string
  previewUrl: string
}

/** GET /api/voices?generation=3.0 返回 */
export interface VoicesResponse {
  generation: TtsGeneration
  sourceUrl: string
  voices: VoiceItem[]
}

/** POST /api/service-connections/:id/preview 返回 */
export interface VoicePreviewResponse {
  voiceId: string
  mimeType: string
  audioBase64: string
  bytes: number
}

/* ------------------------------------------------------------------ */
/* 对局与房间通道（阶段 5）                                            */
/* ------------------------------------------------------------------ */

/** 角色预设（角色库） */
export interface CharacterPreset {
  id: string
  slot: string
  name: string
  style: string
  voices: Record<string, string>
  materialId: string
}

/** 玩法预设（游戏库） */
export interface GamePreset {
  id: string
  name: string
  intro: string
  topic: string
  rulesPackage: Record<string, unknown>
  cast: Array<{ slot: string; characterId: string }>
  scene: { description: string; backgroundId: string }
}

/** 对局列表项（只显示游戏名称） */
export interface GameListItem {
  id: string
  name: string
  status: 'pending' | 'running' | 'paused' | 'ended'
  winner: string | null
  current: boolean
  createdAt: number
  updatedAt: number
}

/** 引擎事件（房间通道与详情接口共用） */
export interface RoomEvent {
  seq: number
  type: string
  source: string
  visibility: string
  payload: Record<string, unknown>
  ts: number
}

/** 确认卡片（裁决 / 保存预设 / 结束 / 删除 / 通用工具调用，计划 9、10） */
export interface VerdictPending {
  id: string
  kind: 'verdict' | 'preset_save' | 'end_game' | 'delete_game' | 'tool_call'
  payload: {
    winner?: string
    reason?: string
    preset?: { id: string; name: string }
    gameId?: string
    name?: string
    tool?: string
    args?: Record<string, unknown>
    summary?: string
  }
  summary?: string
}

/** 房间快照 */
export interface RoomSnapshot {
  type: 'snapshot'
  gameId: string
  status: 'pending' | 'running' | 'paused' | 'ended'
  pauseReason?: string
  stage?: { id: string; name: string }
  actor?: string | null
  controller?: string
  allowedChars?: number | null
  stageTotalSec?: number | null
  quota?: Record<string, number>
  waitingHosting?: boolean
  hostKind?: string
  verdict?: { winner: string; reason: string; status: string } | null
  winner?: string | null
  displaying?: { roleId: string; text: string; committed: boolean; resumeFrom: number } | null
  staged?: { role_id: string; text: string } | null
  control?: Record<string, string>
  statistics?: RoomStatistics | null
  events: RoomEvent[]
  pending?: VerdictPending[]
  topic?: string
  roles?: Array<{ id: string; name: string; faction: string; duty: string }>
  factions?: Array<{ id: string; name: string }>
  gameName?: string
  presetName?: string
  backgroundId?: string
  castMaterials?: Record<string, string>
  directives?: DirectiveItem[]
}

/** 编排指示（阶段 10） */
export interface DirectiveItem {
  id: string
  gameId: string
  text: string
  target: string
  expiryKind: 'actions' | 'stage' | 'event' | 'manual'
  expiryValue?: string
  remaining: number
  status: string
}

export interface RoomStatistics {
  roles: Record<string, { name: string; count: number; chars: number; seconds: number }>
  factions: Record<string, { count: number; chars: number; seconds: number }>
  winner: string | null
  verdictReason: string | null
}

/** 对局详情：单个角色的可见视角（阶段 11） */
export interface GameRoleView {
  gameId: string
  role: { id: string; name: string; faction: string; factionName: string; duty: string }
  topic: string
  status: string
  messages: Array<{ role: 'user' | 'assistant'; content: string }>
  summary: string
  keyFacts: {
    stage: string
    stageTask: string
    quotaLeftSec: number
    allowedChars: number
    controller: string
    stageTotalSec: number | null
    winner: string | null
    compressed: boolean
    totalMessages: number
    directives: string[]
  }
  directives: DirectiveItem[]
}

/** 指挥家事件 */
export interface ConductorEvent {
  type: 'conductor_event'
  kind: 'reply' | 'user_message' | 'pending' | 'work'
  text?: string
  pending?: VerdictPending
  gameId: string
}

/** 指挥家工作对话条目 */
export interface ConductorChat {
  role: string
  content: string
  ts: number
}
