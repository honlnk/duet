<script setup lang="ts">
/**
 * 小屋（首页，路由 /）：对局主界面。
 *
 * 背景与八个小人（左右分列）、头顶气泡（按句揭示）、右下角主持气泡、
 * 底部发言框与指挥家抽屉、常驻控制（开始/暂停/继续、声音开关占位、
 * 后台入口、游戏库、角色库）、待开始预览、裁决确认卡、结算弹窗。
 */
import { computed, onMounted, ref, watch } from 'vue'
import AppLogo from '@/components/AppLogo.vue'
import GameLibraryModal from '@/components/GameLibraryModal.vue'
import CharacterLibraryModal from '@/components/CharacterLibraryModal.vue'
import SettlementModal from '@/components/SettlementModal.vue'
import { useRoomStore } from '@/stores/room'
import { listGames, listLibraryCharacters, listConductorChats, rematchGame } from '@/services/api'
import type { GameListItem } from '@/types/api'

const room = useRoomStore()

const showGameLibrary = ref(false)
const showCharacterLibrary = ref(false)
const showConductor = ref(false)
const games = ref<GameListItem[]>([])
const draft = ref('')
const conductorDraft = ref('')
const voiceOn = ref(true)
const libraryCharacters = ref<Array<{ id: string; slot: string; name: string; materialId: string }>>([])
const conductorMessages = ref<Array<{ role: string; content: string }>>([])
// 自由辩论当值时指定下一位：15 秒不选自动代选（引擎规则兜底）
const nextPickerLeft = ref(0)
let nextPickerTimer: ReturnType<typeof setInterval> | null = null

const materialUrl = (id: string) => `/api/materials/${encodeURIComponent(id)}/file`

const portraitBySlot = computed(() => {
  const map: Record<string, string> = {}
  for (const preset of libraryCharacters.value) {
    map[preset.slot] = materialUrl(preset.materialId)
  }
  // 快照里的素材映射优先（阶段 10：指挥家生图后无需刷新角色库）
  for (const [slot, materialId] of Object.entries(room.castMaterials)) {
    if (materialId) map[slot] = materialUrl(materialId)
  }
  return map
})

const proRoles = computed(() => room.roles.filter((r) => r.faction === 'pro'))
const conRoles = computed(() => room.roles.filter((r) => r.faction === 'con'))

const displayRoleId = computed(() => room.display?.roleId ?? null)
const revealedText = computed(() => {
  const d = room.display
  if (!d) return ''
  const done = d.sentences.slice(0, d.revealed).join('')
  const current = (d.sentences[d.revealed] ?? '').slice(0, d.currentChars)
  return done + current
})

const roleById = computed(() => {
  const map: Record<string, { id: string; name: string; faction: string; duty: string }> = {}
  for (const r of room.roles) map[r.id] = r
  return map
})

const quotaText = (roleId: string) => {
  const own = room.quota[roleId]
  const team = room.quota[`team:${roleId.split('-')[0]}`]
  const value = own !== undefined ? own : team
  if (value === undefined) return ''
  return `${Math.round(value)}s`
}

const hasCurrentGame = computed(() => !!room.gameId)

async function refreshGames() {
  try {
    games.value = (await listGames()).games
  } catch {
    games.value = []
  }
}

async function openCurrentGame() {
  await refreshGames()
  const current = games.value.find((g) => g.current) ?? games.value[0]
  if (current) room.connect(current.id)
}

onMounted(async () => {
  try {
    libraryCharacters.value = (await listLibraryCharacters()).characters
  } catch {
    libraryCharacters.value = []
  }
  await openCurrentGame()
})

function onGameChosen(gameId: string) {
  showGameLibrary.value = false
  room.connect(gameId)
}

function togglePause() {
  if (room.status === 'running') room.pauseGame()
  else if (room.status === 'paused') room.resumeGame()
}

function submitDraft() {
  const text = draft.value.trim()
  if (!text || !room.actor) return
  room.submitSpeech(text)
  draft.value = ''
}

// 余额字数：允许字数随剩余额度变化；低于 20% 提示；到上限自动发送（计划 6）
const remainingChars = computed(() => {
  if (room.allowedChars === null) return null
  return Math.max(0, room.allowedChars - draft.value.length)
})
const quotaLow = computed(() => {
  if (room.allowedChars === null || room.stageTotalSec === null) return false
  const full = Math.floor((room.stageTotalSec * 240) / 60) // 按默认 240 字/分估算满额
  return full > 0 && room.allowedChars < full * 0.2
})

watch(draft, (text) => {
  const cap = room.allowedChars
  if (cap !== null && cap > 0 && text.length >= cap) {
    const clipped = text.slice(0, cap)
    room.submitSpeech(clipped)
    draft.value = ''
  }
})

// 自由辩论当值：15 秒倒计时选下一位，超时收起（引擎规则代选兜底）
const freeStageUserTurn = computed(
  () =>
    room.isActorUserControlled &&
    room.stage?.id === 'free' &&
    room.status === 'running',
)
watch(freeStageUserTurn, (active) => {
  if (active && nextPickerLeft.value === 0) {
    nextPickerLeft.value = 15
    nextPickerTimer = setInterval(() => {
      nextPickerLeft.value -= 1
      if (nextPickerLeft.value <= 0 && nextPickerTimer) {
        clearInterval(nextPickerTimer)
        nextPickerTimer = null
      }
    }, 1000)
  } else if (!active && nextPickerTimer) {
    clearInterval(nextPickerTimer)
    nextPickerTimer = null
    nextPickerLeft.value = 0
  }
})

function pickNext(roleId: string) {
  room.assignNext(roleId)
  if (nextPickerTimer) {
    clearInterval(nextPickerTimer)
    nextPickerTimer = null
  }
  nextPickerLeft.value = 0
}

// ----------------------------- 语音播放（计划 7 / 9.2） -----------------------------
// 服务端逐句合成推 audio_chunk（24kHz/16bit/单声道 PCM，base64）；
// 缓冲约 300ms 后开播，后续边到边播；文字揭示跟随音频进度，无音频回退匀速揭示。
interface ScheduledSentence {
  sentence: number
  startAt: number
  dur: number
}
let audioCtx: AudioContext | null = null
let nextStartTime = 0
let scheduledTotal = 0
let sentenceTimeline: ScheduledSentence[] = []
let audioRevealTimer: ReturnType<typeof setInterval> | null = null
let lastChunkAt = 0
const lastAudioChunk = computed(() => room.audioQueue[room.audioQueue.length - 1] ?? null)

function ensureAudioCtx(): AudioContext {
  if (!audioCtx) audioCtx = new AudioContext()
  return audioCtx
}

function pcmToBuffer(ctx: AudioContext, b64: string): AudioBuffer {
  const bin = atob(b64)
  const bytes = new Uint8Array(bin.length)
  for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i)
  const i16 = new Int16Array(bytes.buffer, 0, Math.floor(bytes.byteLength / 2))
  const buf = ctx.createBuffer(1, Math.max(1, i16.length), 24000)
  const ch = buf.getChannelData(0)
  for (let i = 0; i < i16.length; i += 1) ch[i] = (i16[i] ?? 0) / 32768
  return buf
}

function scheduleChunk(chunk: NonNullable<typeof lastAudioChunk.value>) {
  const ctx = ensureAudioCtx()
  const buf = pcmToBuffer(ctx, chunk.pcm)
  if (nextStartTime === 0) {
    // 首句缓冲约 300ms 再开播（9.2）
    nextStartTime = ctx.currentTime + 0.3
    sentenceTimeline = []
    scheduledTotal = 0
  }
  const src = ctx.createBufferSource()
  src.buffer = buf
  src.connect(ctx.destination)
  src.start(nextStartTime)
  sentenceTimeline.push({ sentence: chunk.sentence, startAt: nextStartTime, dur: buf.duration })
  nextStartTime += buf.duration
  scheduledTotal += buf.duration
  lastChunkAt = Date.now()
  if (!audioRevealTimer) {
    room.audioDriven = true
    audioRevealTimer = setInterval(audioRevealTick, 100)
  }
}

function resetAudioTrack() {
  if (audioRevealTimer) {
    clearInterval(audioRevealTimer)
    audioRevealTimer = null
  }
  sentenceTimeline = []
  nextStartTime = 0
  scheduledTotal = 0
  room.audioDriven = false
}

function audioRevealTick() {
  const ctx = audioCtx
  const d = room.display
  if (!ctx || !d || d.done || ctx.state !== 'running') return
  const t = ctx.currentTime
  for (const s of sentenceTimeline) {
    if (t >= s.startAt && t < s.startAt + s.dur) {
      if (d.revealed < s.sentence) {
        d.revealed = s.sentence
        d.currentChars = 0
        room.reportProgress(s.sentence)
      }
      const sent = d.sentences[s.sentence] ?? ''
      d.currentChars = Math.min(
        sent.length,
        Math.floor((sent.length * (t - s.startAt)) / Math.max(0.05, s.dur)),
      )
      return
    }
  }
  const last = sentenceTimeline[sentenceTimeline.length - 1]
  if (last && t >= last.startAt + last.dur) {
    if (last.sentence >= d.sentences.length - 1) {
      // 末句音频播完：整句揭示收尾
      d.revealed = d.sentences.length
      d.currentChars = 0
      room.reportProgress(d.sentences.length)
      d.done = true
      room.send({ type: 'display_ended' })
      resetAudioTrack()
      return
    }
    // 已播句子全部揭完；后续句子音频未到——超过 5 秒视为合成失败，回退匀速揭示
    d.revealed = last.sentence + 1
    d.currentChars = 0
    if (Date.now() - lastChunkAt > 5000) {
      resetAudioTrack()
    }
  }
}

watch(lastAudioChunk, (chunk) => {
  if (chunk && voiceOn.value && room.status === 'running') scheduleChunk(chunk)
})

// 新展示开始：重置音频轨道（fresh 展示由服务端自动推送；续播由 startDisplay 发 audio_sync）
watch(
  () => room.display && [room.display.roleId, room.display.text].join('|'),
  () => {
    resetAudioTrack()
  },
)

// 声音开关：关=暂停音频回退匀速揭示；开=从当前句边界重新合成续播（7.6）
watch(voiceOn, (on) => {
  const d = room.display
  if (!on) {
    audioCtx?.suspend()
    resetAudioTrack()
  } else if (d && !d.done && room.status === 'running') {
    audioCtx?.resume()
    room.audioSync(d.revealed)
  }
})

// 暂停冻结/继续续播（7.4）
watch(
  () => room.status,
  (status, prev) => {
    if (status === 'paused' && prev === 'running') {
      audioCtx?.suspend()
      resetAudioTrack()
    } else if (status === 'running' && prev === 'paused') {
      audioCtx?.resume()
      const d = room.display
      if (d && !d.done && voiceOn.value) {
        room.audioSync(d.revealed)
      }
    }
  },
)

// ----------------------------- 语音输入（计划 8 / 9.3） -----------------------------
// 麦克风采集（回声消除/降噪/自动增益），重采样 16kHz/16bit/单声道，
// 每 200ms 一包经房间通道转发识别；松开或到达剩余秒数自动停，最终文本直接提交。
const micActive = ref(false)
const micError = ref('')
let micStream: MediaStream | null = null
let micCtx: AudioContext | null = null
let micProcessor: ScriptProcessorNode | null = null
let micSource: MediaStreamAudioSourceNode | null = null
let micBuffer: Int16Array[] = []
let micBufferedSamples = 0
const MIC_RATE = 16000
const MIC_PACKET_SAMPLES = MIC_RATE / 5 // 200ms
let micSecondsLimit = 0
let micStartedAt = 0
let micStopTimer: ReturnType<typeof setInterval> | null = null

const userTurnSeconds = computed(() => {
  if (!room.actor || room.actor === 'conductor') return null
  const own = room.quota[room.actor]
  const team = room.quota[`team:${room.actor.split('-')[0]}`]
  const value = own !== undefined ? own : team
  return value === undefined ? null : value
})
const micLeftSeconds = computed(() => {
  if (!micActive.value) return null
  const used = (Date.now() - micStartedAt) / 1000
  const left = micSecondsLimit - used
  return left > 0 ? Math.ceil(left) : 0
})

async function micStart() {
  if (micActive.value) return
  micError.value = ''
  const limit = userTurnSeconds.value
  if (limit === null || limit <= 0) {
    micError.value = '没有可用发言额度'
    return
  }
  try {
    micStream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    })
  } catch {
    micError.value = '无法访问麦克风（检查浏览器权限）'
    return
  }
  room.asrStart()
  micCtx = new AudioContext({ sampleRate: MIC_RATE })
  micSource = micCtx.createMediaStreamSource(micStream)
  micProcessor = micCtx.createScriptProcessor(4096, 1, 1)
  micBufferedSamples = 0
  micProcessor.onaudioprocess = (ev) => {
    const input = ev.inputBuffer.getChannelData(0)
    const i16 = new Int16Array(input.length)
    for (let i = 0; i < input.length; i += 1) {
      const s = Math.max(-1, Math.min(1, input[i] ?? 0))
      i16[i] = s < 0 ? s * 0x8000 : s * 0x7fff
    }
    micBuffer.push(i16)
    micBufferedSamples += i16.length
    while (micBufferedSamples >= MIC_PACKET_SAMPLES) {
      const packet: number[] = []
      let need = MIC_PACKET_SAMPLES
      while (need > 0 && micBuffer.length > 0) {
        const head = micBuffer[0]
        if (!head) break
        const take = Math.min(need, head.length)
        packet.push(...Array.from(head.slice(0, take)))
        need -= take
        if (take < head.length) micBuffer[0] = head.slice(take)
        else micBuffer.shift()
        micBufferedSamples -= take
      }
      const bytes = new Uint8Array(new Int16Array(packet).buffer)
      let bin = ''
      for (let i = 0; i < bytes.length; i += 1) bin += String.fromCharCode(bytes[i] ?? 0)
      room.asrAudio(btoa(bin))
    }
  }
  micSource.connect(micProcessor)
  micProcessor.connect(micCtx.destination)
  micSecondsLimit = limit
  micStartedAt = Date.now()
  micActive.value = true
  micStopTimer = setInterval(() => {
    if (micLeftSeconds.value !== null && micLeftSeconds.value <= 0) micStop()
  }, 300)
}

function micStop() {
  if (micStopTimer) {
    clearInterval(micStopTimer)
    micStopTimer = null
  }
  micProcessor?.disconnect()
  micSource?.disconnect()
  micStream?.getTracks().forEach((t) => t.stop())
  micCtx?.close()
  micProcessor = null
  micSource = null
  micStream = null
  micCtx = null
  if (micActive.value) {
    micActive.value = false
    room.asrStop()
  }
}

// 最终识别文本：成功直接提交为角色发言（9.3）；失败保留到输入框可手动发送
watch(
  () => room.lastAsrFinal,
  (final) => {
    if (!final) return
    if (!final.failed && final.text.trim()) {
      room.submitSpeech(final.text.trim())
    } else {
      draft.value = final.text
      micError.value = final.failed ? `识别未完成（${final.detail}），已保留文字，可直接发送` : ''
    }
  },
)

// 非运行状态自动松开麦克风
watch(
  () => room.status,
  (s) => {
    if (s !== 'running' && micActive.value) micStop()
  },
)

function sendConductor() {
  const text = conductorDraft.value.trim()
  if (!text) return
  room.conductorChat(text)
  conductorDraft.value = ''
}

async function goToRematch() {
  if (!room.gameId) return
  try {
    const res = await rematchGame(room.gameId)
    room.connect(res.gameId)
  } catch {
    /* 保留在当前局 */
  }
}

function takeoverRole(roleId: string) {
  if (room.currentUserRole === roleId) room.release(roleId)
  else room.takeOver(roleId)
}

function toggleConductor() {
  showConductor.value = !showConductor.value
  if (showConductor.value && !room.conductorFeed.length) {
    // 首次打开：用数据库里的工作记录回填，之后走实时流
    const id = room.gameId
    listConductorChats(id)
      .then((res) => {
        // 回填期间可能已切换对局：过期响应丢弃
        if (id === room.gameId) conductorMessages.value = res.chats
      })
      .catch(() => {
        conductorMessages.value = []
      })
  }
}

// 指挥家创建/切换对局后：历史是全局的，转场时重新回填（回复可能稍后才落库）
watch(
  () => room.gameId,
  (id) => {
    conductorMessages.value = []
    if (!showConductor.value || !id) return
    listConductorChats(id)
      .then((res) => {
        if (id === room.gameId) conductorMessages.value = res.chats
      })
      .catch(() => {
        conductorMessages.value = []
      })
  },
)

const pauseReasonText = computed(() => {
  const map: Record<string, string> = {
    user: '手动暂停',
    viewer_lost: '观看端断开',
    server_restart: '服务中断',
    error: '生成出错',
  }
  return map[room.pauseReason ?? ''] ?? '已暂停'
})

const factionName = (id: string) =>
  room.factions.find((f) => f.id === id)?.name ?? id

// 编排指示时效文案（阶段 10）
const directiveTarget = (target: string) => {
  if (target === 'all') return '全体'
  if (target.startsWith('faction:')) return `阵营 ${factionName(target.split(':', 2)[1] ?? '')}`
  return room.roles.find((r) => r.id === target)?.name ?? target
}
const directiveExpiry = (d: { expiryKind: string; remaining: number }) => {
  if (d.expiryKind === 'actions') return `剩 ${d.remaining} 次行动`
  if (d.expiryKind === 'stage') return '到本阶段结束'
  if (d.expiryKind === 'event') return '到指定事件'
  return '手动撤销'
}

// 抽屉展示：历史消息 + 实时流（同一会话内不重复回填）
const conductorDisplay = computed(() => {
  const history = conductorMessages.value.map((m) => ({
    kind: m.role === 'user' ? ('user' as const) : m.role === 'tool' ? ('work' as const) : ('reply' as const),
    text: m.content,
  }))
  return [...history, ...room.conductorFeed]
})

// 通用确认卡片标题（计划 9.4）
const pendingTitle = computed(() => {
  const p = room.pending
  if (!p) return ''
  if (p.kind === 'verdict') {
    return `指挥家提出裁决：胜方「${factionName(p.payload.winner ?? '')}」`
  }
  if (p.kind === 'preset_save') {
    return `指挥家请求保存玩法预设「${p.payload.preset?.name ?? ''}」`
  }
  if (p.kind === 'end_game') {
    return '指挥家请求结束当前对局'
  }
  if (p.kind === 'delete_game') {
    return `指挥家请求删除对局「${p.payload.name ?? p.payload.gameId ?? ''}」`
  }
  return p.summary ?? '指挥家请求确认'
})
</script>

<template>
  <section class="relative flex min-w-0 flex-1 flex-col overflow-hidden bg-bg">
    <!-- 背景 -->
    <div
      v-if="hasCurrentGame"
      class="absolute inset-0 bg-cover bg-center opacity-90"
      :style="{ backgroundImage: `url(${materialUrl(room.backgroundId || 'background-room')})` }"
    />
    <div v-else class="absolute inset-0 bg-bg" />

    <!-- 顶部：品牌 + 阶段 + 控制条 -->
    <header
      class="relative z-10 flex h-12 shrink-0 items-center gap-3 border-b border-border-subtle bg-bg/80 px-4 backdrop-blur"
    >
      <AppLogo :size="20" />
      <span class="text-sm font-semibold text-text-main">AI 陪玩小屋</span>
      <span
        v-if="room.stage && hasCurrentGame"
        class="rounded bg-bg-hover px-2 py-0.5 text-xs text-text-dim"
      >
        {{ room.stage.name }}
      </span>
      <div class="ml-auto flex items-center gap-1.5">
        <button
          v-if="hasCurrentGame && room.status === 'pending'"
          type="button"
          class="rounded-md bg-accent px-3 py-1 text-sm text-white transition hover:opacity-90"
          @click="room.startGame()"
        >
          开始比赛
        </button>
        <button
          v-else-if="hasCurrentGame && (room.status === 'running' || room.status === 'paused')"
          type="button"
          class="rounded-md border border-border-subtle bg-white px-3 py-1 text-sm text-text-main transition hover:bg-bg-hover"
          @click="togglePause"
        >
          {{ room.status === 'running' ? '暂停' : '继续' }}
        </button>
        <button
          type="button"
          class="rounded-md p-1.5 text-text-dim transition hover:bg-bg-hover hover:text-text-main"
          :title="voiceOn ? '关闭声音' : '开启声音'"
          @click="voiceOn = !voiceOn"
        >
          <svg v-if="voiceOn" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round">
            <path d="M11 5 6 9H3v6h3l5 4V5z" />
            <path d="M15.5 8.5a5 5 0 0 1 0 7" />
          </svg>
          <svg v-else width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round">
            <path d="M11 5 6 9H3v6h3l5 4V5z" />
            <line x1="16" y1="9" x2="21" y2="14" />
            <line x1="21" y1="9" x2="16" y2="14" />
          </svg>
        </button>
        <router-link
          to="/games"
          class="rounded-md px-2.5 py-1 text-sm text-text-dim transition hover:bg-bg-hover hover:text-text-main"
        >
          后台
        </router-link>
        <button
          type="button"
          class="rounded-md px-2.5 py-1 text-sm text-text-dim transition hover:bg-bg-hover hover:text-text-main"
          @click="showGameLibrary = true"
        >
          游戏库
        </button>
        <button
          type="button"
          class="rounded-md px-2.5 py-1 text-sm text-text-dim transition hover:bg-bg-hover hover:text-text-main"
          @click="showCharacterLibrary = true"
        >
          角色库
        </button>
      </div>
    </header>

    <!-- 空态：没有当前对局 -->
    <div v-if="!hasCurrentGame" class="relative z-10 flex flex-1 flex-col items-center justify-center gap-3">
      <h1 class="text-lg font-semibold text-text-main">小屋还没有对局</h1>
      <p class="text-sm text-text-dim">从游戏库选一个玩法，开始第一场辩论。</p>
      <button
        type="button"
        class="rounded-md bg-accent px-4 py-1.5 text-sm text-white transition hover:opacity-90"
        @click="showGameLibrary = true"
      >
        打开游戏库
      </button>
    </div>

    <!-- 舞台 -->
    <div v-else class="relative z-10 flex min-h-0 flex-1 items-stretch justify-between px-6 py-4">
      <!-- 正方 -->
      <div class="flex w-44 flex-col justify-around">
        <div
          v-for="role in proRoles"
          :key="role.id"
          class="relative flex cursor-pointer items-center gap-2"
          title="双击接管"
          @dblclick="takeoverRole(role.id)"
        >
          <div class="relative h-24 w-20 shrink-0">
            <img
              :src="portraitBySlot[role.id]"
              :alt="role.name"
              class="h-full w-full object-contain drop-shadow-md"
              :class="room.currentUserRole === role.id ? 'rounded-lg ring-2 ring-accent' : ''"
            />
          </div>
          <div class="min-w-0">
            <div
              class="truncate text-xs font-medium"
              :class="displayRoleId === role.id ? 'text-accent' : 'text-text-main'"
            >
              {{ role.name }}
              <span v-if="room.currentUserRole === role.id" class="text-accent">（你）</span>
            </div>
            <div class="text-[10px] text-text-dim">{{ quotaText(role.id) }}</div>
          </div>
          <div
            v-if="displayRoleId === role.id"
            class="absolute left-[7.5rem] top-1/2 z-10 w-[22rem] max-w-[40vw] -translate-y-1/2 rounded-xl border border-border-subtle bg-white/95 p-2.5 text-sm leading-relaxed text-text-main shadow-md"
          >
            {{ revealedText || '…' }}
          </div>
        </div>
      </div>

      <!-- 中央：辩题与状态 -->
      <div class="flex min-w-0 flex-1 flex-col items-center justify-center gap-2">
        <div
          v-if="room.topic"
          class="max-w-lg rounded-xl bg-white/90 px-4 py-2 text-center text-sm text-text-main shadow"
        >
          辩题：{{ room.topic }}
        </div>
        <!-- 生效中的编排指示（阶段 10） -->
        <div
          v-for="d in room.directives"
          :key="d.id"
          class="max-w-lg rounded-lg bg-amber-50/95 px-3 py-1 text-center text-xs text-amber-900 shadow"
        >
          编排（{{ directiveTarget(d.target) }} · {{ directiveExpiry(d) }}）：{{ d.text }}
        </div>
        <div
          v-if="room.status === 'paused'"
          class="rounded-lg bg-black/60 px-3 py-1 text-xs text-white"
        >
          {{ pauseReasonText }}，点「继续」恢复
        </div>
        <div v-if="room.status === 'pending'" class="rounded-lg bg-white/90 px-4 py-2 text-sm text-text-main shadow">
          待开始——点上方「开始比赛」
        </div>
        <div
          v-if="room.waitingHosting && room.status === 'running'"
          class="rounded-lg bg-black/50 px-3 py-1 text-xs text-white"
        >
          主持回合进行中…
        </div>
      </div>

      <!-- 反方 -->
      <div class="flex w-44 flex-col justify-around">
        <div
          v-for="role in conRoles"
          :key="role.id"
          class="relative flex cursor-pointer flex-row-reverse items-center gap-2"
          title="双击接管"
          @dblclick="takeoverRole(role.id)"
        >
          <div class="relative h-24 w-20 shrink-0">
            <img
              :src="portraitBySlot[role.id]"
              :alt="role.name"
              class="h-full w-full object-contain drop-shadow-md"
              :class="room.currentUserRole === role.id ? 'rounded-lg ring-2 ring-accent' : ''"
            />
          </div>
          <div class="min-w-0 text-right">
            <div
              class="truncate text-xs font-medium"
              :class="displayRoleId === role.id ? 'text-accent' : 'text-text-main'"
            >
              {{ role.name }}
              <span v-if="room.currentUserRole === role.id" class="text-accent">（你）</span>
            </div>
            <div class="text-[10px] text-text-dim">{{ quotaText(role.id) }}</div>
          </div>
          <div
            v-if="displayRoleId === role.id"
            class="absolute right-[7.5rem] top-1/2 z-10 w-[22rem] max-w-[40vw] -translate-y-1/2 rounded-xl border border-border-subtle bg-white/95 p-2.5 text-sm leading-relaxed text-text-main shadow-md"
          >
            {{ revealedText || '…' }}
          </div>
        </div>
      </div>
    </div>

    <!-- 主持气泡（右下角，保留到被替换） -->
    <div
      v-if="room.hostBubble"
      class="absolute bottom-24 right-6 z-20 max-w-md rounded-xl bg-black/75 px-4 py-2.5 text-sm text-white shadow-lg"
    >
      <span class="mr-1 text-accent">主持人：</span>{{ room.hostBubble }}
    </div>

    <!-- 底部：确认卡 + 发言框 + 指挥家抽屉 -->
    <footer class="relative z-20 shrink-0 border-t border-border-subtle bg-bg/85 px-4 py-2.5 backdrop-blur">
      <!-- 裁决确认卡（输入框正上方常显） -->
      <div
        v-if="room.pending"
        class="mb-2 rounded-lg border border-accent/40 bg-white px-3 py-2 text-sm shadow"
      >
        <div class="font-medium text-text-main">{{ pendingTitle }}</div>
        <div v-if="room.pending.kind === 'verdict'" class="mt-0.5 text-xs text-text-dim">
          {{ room.pending.payload.reason }}
        </div>
        <div class="mt-2 flex items-center gap-2">
          <button
            type="button"
            class="rounded-md bg-accent px-3 py-1 text-xs text-white hover:opacity-90"
            @click="room.resolvePending(room.pending.id, true)"
          >
            {{ room.pending.kind === 'verdict' ? '同意并宣布' : '同意' }}
          </button>
          <button
            type="button"
            class="rounded-md border border-border-subtle px-3 py-1 text-xs text-text-main hover:bg-bg-hover"
            @click="room.resolvePending(room.pending.id, false, draft.trim())"
          >
            不同意
          </button>
          <input
            v-model="draft"
            type="text"
            placeholder="不同意时可在此填写意见"
            class="flex-1 rounded-md border border-border-subtle bg-white px-2 py-1 text-xs outline-none focus:border-accent"
          />
        </div>
      </div>

      <!-- 自由辩论当值：指定下一位（15 秒不选自动代选） -->
      <div
        v-if="freeStageUserTurn && nextPickerLeft > 0"
        class="mb-2 flex flex-wrap items-center gap-1.5 rounded-lg border border-border-subtle bg-white px-3 py-2 text-xs shadow"
      >
        <span class="text-text-dim">指定下一位发言者（{{ nextPickerLeft }}s，不选则自动代选）：</span>
        <button
          v-for="r in room.roles"
          :key="r.id"
          type="button"
          class="rounded-md border border-border-subtle px-2 py-0.5 text-xs text-text-main transition hover:border-accent hover:bg-bg-hover"
          @click="pickNext(r.id)"
        >
          {{ r.name }}
        </button>
      </div>

      <div v-if="micError" class="mb-1.5 text-xs text-danger">{{ micError }}</div>

      <div class="flex items-center gap-2">
        <!-- 用户当值发言框 -->
        <template
          v-if="room.isActorUserControlled && room.actor && room.actor !== 'conductor' && room.status === 'running'"
        >
          <div class="flex min-w-0 flex-1 items-center gap-2">
            <input
              v-model="draft"
              type="text"
              :placeholder="micActive && room.asrPartial ? `识别中：${room.asrPartial}` : `轮到你以「${roleById[room.actor]?.name ?? room.actor}」发言`"
              class="min-w-0 flex-1 rounded-md border border-border-subtle bg-white px-3 py-1.5 text-sm text-text-main outline-none focus:border-accent"
              @keydown.enter="submitDraft"
            />
            <span
              v-if="micActive && micLeftSeconds !== null"
              class="shrink-0 text-xs text-accent"
              title="按剩余发言秒数自动停止"
            >
              🎙 剩 {{ micLeftSeconds }}s
            </span>
            <span
              v-else-if="remainingChars !== null"
              class="shrink-0 text-xs"
              :class="quotaLow ? 'text-danger' : 'text-text-dim'"
              :title="quotaLow ? '额度已低于 20%，请尽快发言' : '剩余可发字数'"
            >
              {{ quotaLow ? '额度不足 20% · ' : '' }}余 {{ remainingChars }} 字
            </span>
          </div>
          <button
            v-if="!micActive"
            type="button"
            class="shrink-0 rounded-md border border-border-subtle bg-white px-2.5 py-1.5 text-sm text-text-main transition hover:bg-bg-hover"
            title="按住语音说话（松开自动识别提交）"
            @pointerdown.prevent="micStart"
            @pointerup.prevent="micStop"
            @pointerleave="micActive && micStop()"
          >
            🎙
          </button>
          <button
            v-else
            type="button"
            class="shrink-0 animate-pulse rounded-md bg-danger px-2.5 py-1.5 text-sm text-white"
            title="松开结束语音"
            @pointerup.prevent="micStop"
          >
            ⏹
          </button>
          <button
            type="button"
            class="shrink-0 rounded-md bg-accent px-3 py-1.5 text-sm text-white hover:opacity-90"
            @click="submitDraft"
          >
            发言
          </button>
        </template>
        <div v-else class="flex-1 text-xs text-text-dim">
          <template v-if="room.status === 'ended'">比赛已结束——可再来一局或去游戏库开新局。</template>
          <template v-else-if="room.currentUserRole && room.status === 'running'">
            你正以「{{ roleById[room.currentUserRole]?.name ?? room.currentUserRole }}」身份在场——轮到你时可在下方发言。
          </template>
          <template v-else-if="room.actor && room.actor !== 'conductor' && room.status === 'running'">
            轮到 {{ roleById[room.actor]?.name ?? room.actor }} 发言…
          </template>
          <template v-else-if="room.status === 'running'">比赛进行中…</template>
          <template v-else>&nbsp;</template>
        </div>
        <button
          v-if="!room.currentUserRole"
          type="button"
          class="shrink-0 rounded-md border border-border-subtle bg-white px-3 py-1.5 text-sm text-text-main transition hover:bg-bg-hover"
          @click="toggleConductor"
        >
          指挥家
        </button>
      </div>

      <!-- 指挥家对话抽屉（接管期间隐藏，计划 6.7） -->
      <div
        v-if="showConductor && !room.currentUserRole"
        class="mt-2 rounded-lg border border-border-subtle bg-white p-2 shadow"
      >
        <div class="max-h-40 space-y-1.5 overflow-y-auto text-sm">
          <div
            v-for="(m, i) in conductorDisplay"
            :key="i"
            class="rounded-md px-2 py-1"
            :class="m.kind === 'user' ? 'bg-bg-hover text-text-main' : m.kind === 'work' ? 'text-text-dim' : 'bg-accent/10 text-text-main'"
          >
            <span class="mr-1 text-[10px] text-text-dim">{{ m.kind === 'user' ? '你' : m.kind === 'work' ? '工作记录' : '指挥家' }}</span>
            {{ m.text }}
          </div>
          <div v-if="!conductorDisplay.length" class="px-2 py-1 text-xs text-text-dim">
            和指挥家说想法：可以自由创建玩法与对局，也可以管理现有对局。
          </div>
        </div>
        <div class="mt-1.5 flex gap-2">
          <input
            v-model="conductorDraft"
            type="text"
            placeholder="对指挥家说…"
            class="flex-1 rounded-md border border-border-subtle bg-white px-2 py-1 text-sm outline-none focus:border-accent"
            @keydown.enter="sendConductor"
          />
          <button
            type="button"
            class="rounded-md bg-accent px-2.5 py-1 text-sm text-white hover:opacity-90"
            @click="sendConductor"
          >
            发送
          </button>
        </div>
      </div>
    </footer>

    <!-- 结算弹窗 -->
    <SettlementModal
      v-if="room.status === 'ended'"
      @close="() => {}"
      @rematch="goToRematch"
    />

    <!-- 游戏库 / 角色库 -->
    <GameLibraryModal v-if="showGameLibrary" @close="showGameLibrary = false" @chosen="onGameChosen" />
    <CharacterLibraryModal v-if="showCharacterLibrary" @close="showCharacterLibrary = false" />
  </section>
</template>
