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
  if (showConductor.value) {
    listConductorChats(room.gameId)
      .then((res) => {
        conductorMessages.value = res.chats
      })
      .catch(() => {
        conductorMessages.value = []
      })
  }
}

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
</script>

<template>
  <section class="relative flex min-w-0 flex-1 flex-col overflow-hidden bg-bg">
    <!-- 背景 -->
    <div
      v-if="hasCurrentGame"
      class="absolute inset-0 bg-cover bg-center opacity-90"
      :style="{ backgroundImage: `url(${materialUrl('background-room')})` }"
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
          class="flex cursor-pointer items-center gap-2"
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
            class="ml-1 max-w-[26rem] flex-1 rounded-xl border border-border-subtle bg-white/95 p-2.5 text-sm leading-relaxed text-text-main shadow-md"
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
          class="flex cursor-pointer flex-row-reverse items-center gap-2"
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
            class="mr-1 max-w-[26rem] flex-1 rounded-xl border border-border-subtle bg-white/95 p-2.5 text-sm leading-relaxed text-text-main shadow-md"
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
        <div class="font-medium text-text-main">
          指挥家提出裁决：胜方「{{ factionName(room.pending.payload.winner) }}」
        </div>
        <div class="mt-0.5 text-xs text-text-dim">{{ room.pending.payload.reason }}</div>
        <div class="mt-2 flex items-center gap-2">
          <button
            type="button"
            class="rounded-md bg-accent px-3 py-1 text-xs text-white hover:opacity-90"
            @click="room.resolvePending(room.pending.id, true)"
          >
            同意并宣布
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

      <div class="flex items-center gap-2">
        <!-- 用户当值发言框 -->
        <template
          v-if="room.isActorUserControlled && room.actor && room.actor !== 'conductor' && room.status === 'running'"
        >
          <div class="flex min-w-0 flex-1 items-center gap-2">
            <input
              v-model="draft"
              type="text"
              :placeholder="`轮到你以「${roleById[room.actor]?.name ?? room.actor}」发言`"
              class="min-w-0 flex-1 rounded-md border border-border-subtle bg-white px-3 py-1.5 text-sm text-text-main outline-none focus:border-accent"
              @keydown.enter="submitDraft"
            />
            <span
              v-if="remainingChars !== null"
              class="shrink-0 text-xs"
              :class="quotaLow ? 'text-danger' : 'text-text-dim'"
              :title="quotaLow ? '额度已低于 20%，请尽快发言' : '剩余可发字数'"
            >
              {{ quotaLow ? '额度不足 20% · ' : '' }}余 {{ remainingChars }} 字
            </span>
          </div>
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
            v-for="(m, i) in conductorMessages"
            :key="i"
            class="rounded-md px-2 py-1"
            :class="m.role === 'user' ? 'bg-bg-hover text-text-main' : 'bg-accent/10 text-text-main'"
          >
            <span class="mr-1 text-[10px] text-text-dim">{{ m.role === 'user' ? '你' : '指挥家' }}</span>
            {{ m.content }}
          </div>
          <div v-if="!conductorMessages.length" class="px-2 py-1 text-xs text-text-dim">
            和主持人聊聊局势（阶段 9 起可自由创建对局）。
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
