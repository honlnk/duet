/**
 * 房间 Store（阶段 5）：小屋页与对局的实时状态。
 *
 * 职责：
 * - 维护与 /ws/room/{gameId} 的连接（断线自动重连，重连后收快照）
 * - 快照 / 事件 / game_update / display_command / conductor_event 的状态落地
 * - 文字展示节奏：按句末标点切句、按语速匀速揭示、上报 display_started/progress/ended
 * - 主持气泡 3 秒后进入下一阶段（气泡保留到被替换，Q-18）
 */
import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { buildRoomWsUrl } from '@/services/api'
import type {
  DirectiveItem,
  RoomEvent,
  RoomSnapshot,
  RoomStatistics,
  VerdictPending,
} from '@/types/api'

const CHARS_PER_SEC = 4.5 // 语速揭示：约 270 字/分（文字版节奏）

export interface DisplayState {
  roleId: string
  text: string
  sentences: string[]
  revealed: number // 已完整揭示的句数
  currentChars: number // 当前句已揭示字符数
  done: boolean
  resumedFrom: number
}

export interface AudioChunkMsg {
  roleId: string
  sentence: number
  pcm: string
  durationMs: number
}

export interface AsrFinalMsg {
  text: string
  failed: boolean
  detail: string
}

export const useRoomStore = defineStore('room', () => {
  const gameId = ref('')
  const status = ref<'pending' | 'running' | 'paused' | 'ended' | ''>('')
  const pauseReason = ref<string | null>(null)
  const stage = ref<{ id: string; name: string } | null>(null)
  const actor = ref<string | null>(null)
  const controller = ref<string>('system')
  const allowedChars = ref<number | null>(null)
  const stageTotalSec = ref<number | null>(null)
  const quota = ref<Record<string, number>>({})
  const waitingHosting = ref(false)
  const verdict = ref<{ winner: string; reason: string; status: string } | null>(null)
  const winner = ref<string | null>(null)
  const statistics = ref<RoomStatistics | null>(null)
  const control = ref<Record<string, string>>({})
  const events = ref<RoomEvent[]>([])
  const pending = ref<VerdictPending | null>(null)
  const roles = ref<Array<{ id: string; name: string; faction: string; duty: string }>>([])
  const factions = ref<Array<{ id: string; name: string }>>([])
  const topic = ref('')
  const gameName = ref('')
  const presetName = ref('')
  /** 舞台背景与角色素材（阶段 10：指挥家生图后随快照更新） */
  const backgroundId = ref('background-room')
  const castMaterials = ref<Record<string, string>>({})
  /** 编排指示（阶段 10，只注入角色上下文） */
  const directives = ref<DirectiveItem[]>([])

  /** 主持气泡：保留到被下一条替换 */
  const hostBubble = ref('')
  let hostTimer: ReturnType<typeof setTimeout> | null = null
  /** 展示状态（流水线） */
  const display = ref<DisplayState | null>(null)
  let revealTimer: ReturnType<typeof setInterval> | null = null
  /** 语音播放（计划 7）：服务端推送的音频块队列；揭示是否由音频驱动 */
  const audioQueue = ref<AudioChunkMsg[]>([])
  const audioDriven = ref(false)
  /** 语音输入（计划 8）：增量识别文本 */
  const asrPartial = ref('')
  const lastAsrFinal = ref<AsrFinalMsg | null>(null)
  /** 指挥家实时流（计划 9）：用户消息 / 工具工作记录 / 回复 */
  const conductorFeed = ref<Array<{ kind: 'user' | 'work' | 'reply'; text: string }>>([])

  const connected = ref(false)
  let ws: WebSocket | null = null
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null
  let closedByUser = false

  const currentUserRole = computed(
    () => Object.keys(control.value).find((rid) => control.value[rid] === 'user') ?? null,
  )
  const isActorUserControlled = computed(
    () => !!actor.value && (actor.value === 'conductor' || currentUserRole.value === actor.value),
  )
  const speechEvents = computed(() => events.value.filter((e) => e.type === 'speech'))

  // ----------------------------- 连接 -----------------------------

  function connect(id: string) {
    close()
    gameId.value = id
    closedByUser = false
    const sock = new WebSocket(buildRoomWsUrl(id))
    ws = sock
    sock.onopen = () => {
      if (ws !== sock) return
      connected.value = true
    }
    sock.onmessage = (ev) => {
      // 旧连接的尾巴消息不落地（避免覆盖新对局状态）
      if (ws !== sock) return
      try {
        handleMessage(JSON.parse(ev.data as string))
      } catch {
        /* 忽略解析错误 */
      }
    }
    sock.onclose = () => {
      // 已被新连接取代时不再重连（否则会引发跨对局重连风暴）
      if (ws !== sock) return
      connected.value = false
      if (!reconnectTimer) {
        reconnectTimer = setTimeout(() => {
          reconnectTimer = null
          connect(id)
        }, 1500)
      }
    }
    sock.onerror = () => {}
  }

  function close() {
    closedByUser = true
    if (reconnectTimer) {
      clearTimeout(reconnectTimer)
      reconnectTimer = null
    }
    stopReveal()
    const sock = ws
    ws = null
    sock?.close()
    connected.value = false
  }

  function send(msg: Record<string, unknown>) {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(msg))
    }
  }

  // ----------------------------- 消息处理 -----------------------------

  function handleMessage(msg: Record<string, unknown>) {
    const type = msg.type as string
    if (type === 'snapshot') {
      applySnapshot(msg as unknown as RoomSnapshot)
    } else if (type === 'event') {
      const event = msg.event as RoomEvent
      if (!events.value.some((e) => e.seq === event.seq)) {
        events.value.push(event)
        events.value.sort((a, b) => a.seq - b.seq)
      }
      onEvent(event)
    } else if (type === 'game_update') {
      applySnapshot({ ...msg, events: undefined } as unknown as RoomSnapshot)
    } else if (type === 'display_command') {
      startDisplay(
        String(msg.roleId),
        String(msg.text),
        Number(msg.resumeFrom ?? 0),
      )
    } else if (type === 'audio_chunk') {
      audioQueue.value.push({
        roleId: String(msg.roleId),
        sentence: Number(msg.sentence),
        pcm: String(msg.pcm),
        durationMs: Number(msg.durationMs),
      })
    } else if (type === 'conductor_event') {
      handleConductorEvent(msg)
    } else if (type === 'game_changed') {
      // 指挥家创建/切换/再来一局：页面转场到新对局（计划 9）
      // 转场后旧的实时流已无意义，清空；抽屉会从全局记录回填
      conductorFeed.value = []
      if (msg.gameId) connect(String(msg.gameId))
    } else if (type === 'asr_partial') {
      asrPartial.value = String(msg.text ?? '')
    } else if (type === 'asr_final') {
      asrPartial.value = ''
      lastAsrFinal.value = {
        text: String(msg.text ?? ''),
        failed: Boolean(msg.failed),
        detail: String(msg.detail ?? ''),
      }
    } else if (type === 'error') {
      console.warn('[room]', msg.detail)
    }
  }

  function applySnapshot(snap: RoomSnapshot) {
    status.value = snap.status
    pauseReason.value = snap.pauseReason ?? null
    stage.value = snap.stage ?? null
    actor.value = snap.actor ?? null
    controller.value = snap.controller ?? 'system'
    allowedChars.value = snap.allowedChars ?? null
    stageTotalSec.value = snap.stageTotalSec ?? null
    quota.value = snap.quota ?? {}
    waitingHosting.value = snap.waitingHosting ?? false
    verdict.value = snap.verdict ?? null
    winner.value = snap.winner ?? null
    statistics.value = snap.statistics ?? null
    control.value = snap.control ?? {}
    roles.value = snap.roles ?? []
    factions.value = snap.factions ?? []
    topic.value = snap.topic ?? ''
    gameName.value = snap.gameName ?? ''
    presetName.value = snap.presetName ?? ''
    backgroundId.value = snap.backgroundId || 'background-room'
    castMaterials.value = snap.castMaterials ?? {}
    directives.value = snap.directives ?? []
    if (snap.events) {
      events.value = [...snap.events]
    }
    pending.value = snap.pending?.[0] ?? null
    // 快照里如果有一句正在展示（重启续播），恢复展示状态
    if (snap.displaying && snap.status === 'running') {
      startDisplay(
        snap.displaying.roleId,
        snap.displaying.text,
        snap.displaying.resumeFrom ?? 0,
      )
    } else if (snap.status !== 'running') {
      display.value = null
      stopReveal()
    }
  }

  function onEvent(event: RoomEvent) {
    if (event.type === 'host_message') {
      showHostBubble(String(event.payload.text ?? ''))
    } else if (event.type === 'verdict_proposed') {
      // 待确认卡片由 pending（conductor_event / snapshot）驱动
    } else if (event.type === 'game_ended') {
      status.value = 'ended'
    }
  }

  function showHostBubble(text: string) {
    hostBubble.value = text
    if (hostTimer) clearTimeout(hostTimer)
    // 3 秒后进入下一阶段（视觉强调淡出；气泡保留）
    hostTimer = setTimeout(() => {
      hostTimer = null
    }, 3000)
  }

  // ----------------------------- 文字展示节奏 -----------------------------

  function splitSentences(text: string): string[] {
    const out: string[] = []
    let buf = ''
    for (const ch of text) {
      buf += ch
      if ('。！？；!?;…'.includes(ch)) {
        out.push(buf)
        buf = ''
      }
    }
    if (buf) out.push(buf)
    return out.filter((s) => s.trim())
  }

  function startDisplay(roleId: string, text: string, resumedFrom: number) {
    stopReveal()
    audioQueue.value = []
    audioDriven.value = false
    const sentences = splitSentences(text)
    display.value = {
      roleId,
      text,
      sentences,
      revealed: resumedFrom,
      currentChars: 0,
      done: false,
      resumedFrom,
    }
    // 上报展示开始（提交点）
    send({ type: 'display_started' })
    for (let i = 0; i < resumedFrom; i += 1) {
      send({ type: 'display_progress', sentenceIndex: i + 1 })
    }
    if (resumedFrom >= sentences.length) {
      finishDisplay()
      return
    }
    if (resumedFrom > 0) {
      // 断线重连/恢复：从句边界重新合成剩余句子（7.4）
      send({ type: 'audio_sync', sentence: resumedFrom })
    }
    revealTimer = setInterval(() => tickReveal(), 60)
  }

  function tickReveal() {
    const d = display.value
    if (!d || d.done) return
    if (status.value !== 'running') return // 暂停冻结（7.4）
    if (audioDriven.value) return // 揭示由音频进度驱动（计划 7.2）
    const sentence = d.sentences[d.revealed]
    if (!sentence) {
      finishDisplay()
      return
    }
    // 按语速匀速揭示：每 60ms 推进 60 × CHARS_PER_SEC 个字符
    d.currentChars += Math.max(1, Math.round(CHARS_PER_SEC * 0.06))
    if (d.currentChars >= sentence.length) {
      d.revealed += 1
      d.currentChars = 0
      send({ type: 'display_progress', sentenceIndex: d.revealed })
      if (d.revealed >= d.sentences.length) {
        finishDisplay()
      }
    }
  }

  function finishDisplay() {
    const d = display.value
    if (!d || d.done) return
    d.done = true
    d.revealed = d.sentences.length
    stopReveal()
    send({ type: 'display_ended' })
  }

  function stopReveal() {
    if (revealTimer) {
      clearInterval(revealTimer)
      revealTimer = null
    }
  }

  // ----------------------------- 操作 -----------------------------

  function startGame() {
    send({ type: 'start' })
  }
  function pauseGame() {
    send({ type: 'pause' })
  }
  function resumeGame() {
    send({ type: 'resume' })
  }
  function submitSpeech(text: string, nextChoice?: string) {
    send({ type: 'submit_speech', text, ...(nextChoice ? { nextChoice } : {}) })
  }
  function assignNext(roleId: string) {
    send({ type: 'assign_next', roleId })
  }
  function takeOver(roleId: string) {
    send({ type: 'takeover', roleId })
  }
  function release(roleId: string) {
    send({ type: 'release', roleId })
  }
  function conductorChat(text: string) {
    send({ type: 'conductor_chat', text })
  }
  function resolvePending(pendingId: string, approved: boolean, note = '') {
    send({ type: 'resolve_pending', pendingId, approved, note })
  }
  /** 音频进度从句 N 重新合成（重连/恢复/开声） */
  function audioSync(sentence: number) {
    send({ type: 'audio_sync', sentence })
  }
  /** 语音输入（9.3） */
  function asrStart() {
    asrPartial.value = ''
    lastAsrFinal.value = null
    send({ type: 'asr_start' })
  }
  function asrAudio(pcmB64: string) {
    send({ type: 'asr_audio', pcm: pcmB64 })
  }
  function asrStop() {
    send({ type: 'asr_stop' })
  }
  /** 音频驱动的揭示上报句边界（进度口径与匀速揭示一致） */
  function reportProgress(sentenceIndex: number) {
    send({ type: 'display_progress', sentenceIndex })
  }

  function handleConductorEvent(msg: Record<string, unknown>) {
    const kind = String(msg.kind ?? '')
    if (kind === 'pending' && msg.pending) {
      pending.value = msg.pending as VerdictPending
      return
    }
    if (kind === 'reply' && msg.text) {
      conductorFeed.value.push({ kind: 'reply', text: String(msg.text) })
    } else if (kind === 'work' && msg.text) {
      conductorFeed.value.push({ kind: 'work', text: String(msg.text) })
    } else if (kind === 'user_message' && msg.text) {
      conductorFeed.value.push({ kind: 'user', text: String(msg.text) })
    }
  }

  return {
    gameId,
    status,
    pauseReason,
    stage,
    actor,
    controller,
    allowedChars,
    stageTotalSec,
    quota,
    waitingHosting,
    verdict,
    winner,
    statistics,
    control,
    events,
    pending,
    roles,
    factions,
    topic,
    gameName,
    presetName,
    backgroundId,
    castMaterials,
    directives,
    hostBubble,
    display,
    audioQueue,
    audioDriven,
    asrPartial,
    lastAsrFinal,
    conductorFeed,
    connected,
    currentUserRole,
    isActorUserControlled,
    speechEvents,
    handleConductorEvent,
    connect,
    close,
    send,
    startGame,
    pauseGame,
    resumeGame,
    submitSpeech,
    assignNext,
    takeOver,
    release,
    conductorChat,
    resolvePending,
    audioSync,
    reportProgress,
    asrStart,
    asrAudio,
    asrStop,
  }
})
