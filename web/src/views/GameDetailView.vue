<script setup lang="ts">
/**
 * 对局详情（路由 /games/:id，阶段 11）：左侧事件流/角色视角，右侧状态与资产摘要。
 * 事件按阶段分组；角色视角展示该角色记得的消息、关键事实与压缩摘要。
 */
import { computed, onMounted, ref } from 'vue'
import { getGameDetail, getGameRoleView } from '@/services/api'
import type { DirectiveItem, GameRoleView, RoomEvent } from '@/types/api'

const props = defineProps<{ id: string }>()

const detail = ref<Record<string, any> | null>(null)
const loading = ref(true)
const missing = ref(false)
const tab = ref<'events' | 'roles'>('events')
const selectedRole = ref('')
const roleView = ref<GameRoleView | null>(null)
const roleLoading = ref(false)
let roleRequest = 0

const events = computed<RoomEvent[]>(() => (detail.value?.events as RoomEvent[]) ?? [])
const roles = computed<Array<{ id: string; name: string; faction: string; duty: string }>>(
  () => (detail.value?.roles as any[]) ?? [],
)
const factions = computed<Array<{ id: string; name: string }>>(
  () => (detail.value?.factions as any[]) ?? [],
)
const quota = computed<Record<string, number>>(() => (detail.value?.quota as any) ?? {})
const control = computed<Record<string, string>>(() => (detail.value?.control as any) ?? {})
const directives = computed<DirectiveItem[]>(
  () =>
    (detail.value?.directivesAll ?? detail.value?.directives ?? []) as DirectiveItem[],
)
const statistics = computed<Record<string, any> | null>(
  () => (detail.value?.statistics as any) ?? null,
)

const STATUS_TEXT: Record<string, string> = {
  pending: '待开始',
  running: '进行中',
  paused: '已暂停',
  ended: '已结束',
}

/** 事件载荷里的内部原因代号 → 中文（未知代号原样显示）。 */
const PAUSE_REASON_TEXT: Record<string, string> = {
  user: '用户手动暂停',
  error: '生成出错',
  viewer_lost: '观看端断开',
  server_restart: '服务重启',
}

const ERROR_WHERE_TEXT: Record<string, string> = {
  hosting: '主持回合',
  completion: '阶段完成判定',
  tts: '语音合成',
}

const END_REASON_TEXT: Record<string, string> = {
  user_request: '用户结束',
  verdict_declared: '裁决已宣布',
}

const factionName = (id: string) => factions.value.find((f) => f.id === id)?.name ?? id
const roleName = (id: string) => roles.value.find((r) => r.id === id)?.name ?? id
const statusText = computed(() => STATUS_TEXT[String(detail.value?.status ?? '')] ?? detail.value?.status)
const stageName = computed(() => detail.value?.stage?.name ?? '')
const actorName = computed(() => {
  const actor = detail.value?.actor
  if (!actor) return ''
  if (actor === 'conductor') return '主持人'
  return roleName(String(actor))
})
const winnerName = computed(() => {
  const w = detail.value?.winner
  return w ? factionName(String(w)) : ''
})

const roleGroups = computed(() =>
  factions.value.map((f) => ({
    ...f,
    roles: roles.value.filter((r) => r.faction === f.id),
  })),
)

/** 事件按阶段分组（stage_entered 作为组标题）。 */
const eventGroups = computed(() => {
  const groups: Array<{ name: string; events: RoomEvent[] }> = []
  let current: { name: string; events: RoomEvent[] } | null = null
  for (const e of events.value) {
    if (e.type === 'stage_entered') {
      current = { name: String(e.payload.name ?? e.payload.stage ?? '阶段'), events: [] }
      groups.push(current)
      continue
    }
    if (!current) {
      current = { name: '开局', events: [] }
      groups.push(current)
    }
    current.events.push(e)
  }
  return groups
})

function eventLine(e: RoomEvent): { time: string; text: string; tone: string } {
  const time = new Date(e.ts * 1000).toLocaleTimeString()
  const p = e.payload ?? {}
  const tone = 'text-text-main'
  switch (e.type) {
    case 'game_started':
      return { time, text: '比赛开始', tone: 'text-text-dim' }
    case 'stage_entered':
      return { time, text: `进入阶段：${p.name ?? p.stage}`, tone: 'text-text-dim' }
    case 'host_message':
      return { time, text: `主持人：${p.text ?? ''}`, tone: 'text-accent' }
    case 'speech':
      return { time, text: `${p.roleName ?? roleName(e.source)}：${p.text ?? ''}`, tone }
    case 'next_assigned':
      return { time, text: `指定下一位发言者：${roleName(String(p.next ?? ''))}`, tone: 'text-text-dim' }
    case 'quota_reminder':
      return { time, text: `额度提醒：${roleName(String(p.role ?? ''))} 剩余不足 ${p.leftSec ?? ''} 秒`, tone: 'text-amber-700' }
    case 'speech_skipped': {
      const reason = p.reason === 'quota_below_min' ? '剩余额度不足' : String(p.reason ?? '')
      return {
        time,
        text: `跳过发言：${roleName(e.source)}${reason ? `（${reason}）` : ''}`,
        tone: 'text-amber-700',
      }
    }
    case 'error': {
      const where = String(p.where ?? '')
      const whereText = ERROR_WHERE_TEXT[where] ?? where
      return {
        time,
        text: `错误${whereText ? `（${whereText}）` : ''}：${p.detail ?? '未知错误'}`,
        tone: 'text-danger',
      }
    }
    case 'result_declared': {
      const winner = String(p.winner ?? '')
      return {
        time,
        text: winner ? `宣布结果：${factionName(winner)} 获胜` : '宣布比赛结果',
        tone: 'text-accent',
      }
    }
    case 'verdict_proposed':
      return { time, text: `裁决提案：${factionName(String(p.winner ?? ''))}（${p.reason ?? ''}）`, tone }
    case 'verdict_confirmed':
      return { time, text: `裁决确认：${factionName(String(p.winner ?? ''))}`, tone }
    case 'verdict_rejected':
      return { time, text: `裁决被否决${p.note ? `：${p.note}` : ''}`, tone: 'text-amber-700' }
    case 'game_ended': {
      const reason = String(p.reason ?? '')
      const reasonText = END_REASON_TEXT[reason] ?? (reason || '正常结束')
      return { time, text: `比赛结束（${reasonText}）`, tone: 'text-text-dim' }
    }
    case 'takeover':
      return {
        time,
        text:
          p.controller === 'ai'
            ? `${roleName(String(p.role ?? ''))} 交还 AI`
            : `${roleName(String(p.role ?? ''))} 被用户接管`,
        tone: 'text-text-dim',
      }
    case 'release':
      return { time, text: `${roleName(String(p.role ?? ''))} 交还 AI`, tone: 'text-text-dim' }
    case 'game_paused': {
      const reason = String(p.reason ?? '')
      const reasonText = PAUSE_REASON_TEXT[reason] ?? reason
      return {
        time,
        text: `对局暂停${reasonText ? `：${reasonText}` : ''}`,
        tone: 'text-text-dim',
      }
    }
    case 'game_resumed':
      return { time, text: '对局恢复', tone: 'text-text-dim' }
    default:
      return { time, text: e.type, tone: 'text-text-dim' }
  }
}

function directiveTarget(target: string) {
  if (target === 'all') return '全体'
  if (target.startsWith('faction:')) return `阵营 ${factionName(target.split(':', 2)[1] ?? '')}`
  return roleName(target)
}

function directiveExpiry(d: DirectiveItem) {
  if (d.status === 'revoked') return '已撤销'
  if (d.status === 'expired') return '已失效'
  if (d.expiryKind === 'actions') return `剩 ${d.remaining} 次行动`
  if (d.expiryKind === 'stage') return '到本阶段结束'
  if (d.expiryKind === 'event') return '到指定事件'
  return '手动撤销'
}

function quotaText(roleId: string) {
  const left = quota.value[roleId]
  return left === undefined ? '—' : `${Math.round(left)}s`
}

async function selectRole(roleId: string) {
  tab.value = 'roles'
  if (selectedRole.value === roleId && roleView.value) return
  selectedRole.value = roleId
  roleView.value = null
  roleLoading.value = true
  const request = ++roleRequest
  try {
    const view = await getGameRoleView(props.id, roleId)
    if (request === roleRequest) roleView.value = view
  } catch {
    if (request === roleRequest) roleView.value = null
  } finally {
    if (request === roleRequest) roleLoading.value = false
  }
}

function switchTab(next: 'events' | 'roles') {
  tab.value = next
  const first = roles.value[0]
  if (next === 'roles' && !selectedRole.value && first) {
    void selectRole(first.id)
  }
}

onMounted(async () => {
  try {
    detail.value = await getGameDetail(props.id)
  } catch {
    missing.value = true
  } finally {
    loading.value = false
  }
})
</script>

<template>
  <section class="flex min-w-0 flex-1 flex-col bg-bg">
    <header class="flex h-12 shrink-0 items-center gap-3 border-b border-border-subtle px-4">
      <router-link to="/games" class="text-sm text-text-dim transition hover:text-text-main">
        ← 列表
      </router-link>
      <h1 class="truncate text-base font-semibold text-text-main">
        {{ detail?.name ?? detail?.gameName ?? detail?.presetName ?? '对局详情' }}
      </h1>
      <span v-if="detail?.status" class="rounded bg-bg-hover px-2 py-0.5 text-xs text-text-dim">
        {{ statusText }}
      </span>
      <span v-if="stageName" class="text-xs text-text-dim">阶段：{{ stageName }}</span>
      <span v-if="winnerName" class="text-xs text-accent">胜方：{{ winnerName }}</span>
    </header>

    <div v-if="loading" class="flex-1 py-8 text-center text-sm text-text-dim">加载中…</div>
    <div v-else-if="missing" class="flex-1 py-8 text-center text-sm text-text-dim">对局不存在。</div>
    <div v-else class="flex min-h-0 flex-1">
      <!-- 左：事件流 / 角色视角 -->
      <div class="flex min-w-0 flex-1 flex-col border-r border-border-subtle">
        <div class="flex shrink-0 items-center gap-1 border-b border-border-subtle px-4 py-2">
          <button
            type="button"
            class="rounded-md px-3 py-1 text-xs transition"
            :class="tab === 'events' ? 'bg-accent text-white' : 'text-text-dim hover:bg-bg-hover'"
            @click="switchTab('events')"
          >
            事件流
          </button>
          <button
            type="button"
            class="rounded-md px-3 py-1 text-xs transition"
            :class="tab === 'roles' ? 'bg-accent text-white' : 'text-text-dim hover:bg-bg-hover'"
            @click="switchTab('roles')"
          >
            角色视角
          </button>
          <span v-if="tab === 'events'" class="ml-auto text-xs text-text-dim">
            共 {{ events.length }} 条事件
          </span>
        </div>

        <!-- 事件流：按阶段分组 -->
        <div v-if="tab === 'events'" class="min-h-0 flex-1 overflow-y-auto p-4">
          <div v-if="!events.length" class="py-6 text-center text-sm text-text-dim">还没有事件。</div>
          <div v-for="(group, gi) in eventGroups" :key="gi" class="mx-auto mb-4 max-w-2xl">
            <div class="mb-1.5 flex items-center gap-2">
              <span class="rounded bg-bg-hover px-2 py-0.5 text-xs font-medium text-text-main">
                {{ group.name }}
              </span>
              <span class="text-[11px] text-text-dim">{{ group.events.length }} 条</span>
            </div>
            <ul class="space-y-1.5 border-l-2 border-border-subtle pl-3">
              <li v-for="e in group.events" :key="e.seq" class="flex gap-2 text-sm">
                <span class="shrink-0 pt-0.5 text-xs text-text-dim">{{ eventLine(e).time }}</span>
                <span class="min-w-0 flex-1 leading-relaxed" :class="eventLine(e).tone">
                  {{ eventLine(e).text }}
                </span>
              </li>
            </ul>
          </div>
        </div>

        <!-- 角色视角 -->
        <div v-else class="flex min-h-0 flex-1 flex-col">
          <div class="flex shrink-0 flex-wrap gap-1.5 border-b border-border-subtle px-4 py-2">
            <button
              v-for="role in roles"
              :key="role.id"
              type="button"
              class="rounded-full px-2.5 py-1 text-xs transition"
              :class="
                selectedRole === role.id
                  ? 'bg-accent text-white'
                  : 'border border-border-subtle text-text-main hover:bg-bg-hover'
              "
              @click="selectRole(role.id)"
            >
              {{ role.name }}
              <span class="opacity-70">· {{ factionName(role.faction) }}</span>
            </button>
          </div>
          <div class="min-h-0 flex-1 overflow-y-auto p-4">
            <div v-if="roleLoading" class="py-6 text-center text-sm text-text-dim">加载角色视角…</div>
            <div v-else-if="!roleView" class="py-6 text-center text-sm text-text-dim">选择上方角色查看其视角。</div>
            <div v-else class="mx-auto max-w-2xl space-y-3">
              <div
                v-if="roleView.summary"
                class="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs leading-relaxed text-amber-900"
              >
                <div class="mb-0.5 font-medium">记忆摘要（早期对话已压缩）</div>
                {{ roleView.summary }}
              </div>
              <div class="grid grid-cols-2 gap-2 sm:grid-cols-4">
                <div class="rounded-lg bg-white px-2.5 py-2 shadow-sm">
                  <div class="text-[11px] text-text-dim">阶段 / 任务</div>
                  <div class="mt-0.5 text-xs text-text-main">
                    {{ roleView.keyFacts.stage || '—' }}<template v-if="roleView.keyFacts.stageTask"> · {{ roleView.keyFacts.stageTask }}</template>
                  </div>
                </div>
                <div class="rounded-lg bg-white px-2.5 py-2 shadow-sm">
                  <div class="text-[11px] text-text-dim">剩余额度</div>
                  <div class="mt-0.5 text-xs text-text-main">
                    {{ Math.round(roleView.keyFacts.quotaLeftSec) }}s
                    <span class="text-text-dim">/ 本次最多 {{ roleView.keyFacts.allowedChars }} 字</span>
                  </div>
                </div>
                <div class="rounded-lg bg-white px-2.5 py-2 shadow-sm">
                  <div class="text-[11px] text-text-dim">控制者</div>
                  <div class="mt-0.5 text-xs text-text-main">
                    {{ roleView.keyFacts.controller === 'user' ? '用户接管' : 'AI' }}
                  </div>
                </div>
                <div class="rounded-lg bg-white px-2.5 py-2 shadow-sm">
                  <div class="text-[11px] text-text-dim">记忆条数</div>
                  <div class="mt-0.5 text-xs text-text-main">
                    {{ roleView.messages.length }} 条
                    <span class="text-text-dim">/ 累计 {{ roleView.keyFacts.totalMessages }} 条</span>
                  </div>
                </div>
              </div>
              <div v-if="roleView.directives.length" class="rounded-lg bg-amber-50/90 px-3 py-2 text-xs text-amber-900">
                <div class="mb-1 font-medium">生效中的编排指示</div>
                <div v-for="d in roleView.directives" :key="d.id" class="leading-relaxed">· {{ d.text }}</div>
              </div>
              <div class="space-y-2">
                <div
                  v-for="(m, mi) in roleView.messages"
                  :key="mi"
                  class="flex"
                  :class="m.role === 'assistant' ? 'justify-end' : 'justify-start'"
                >
                  <div
                    class="max-w-[85%] rounded-xl px-3 py-2 text-sm leading-relaxed shadow-sm"
                    :class="
                      m.role === 'assistant'
                        ? 'bg-accent/10 text-text-main'
                        : 'bg-white text-text-main'
                    "
                  >
                    <div class="mb-0.5 text-[11px]" :class="m.role === 'assistant' ? 'text-accent' : 'text-text-dim'">
                      {{ m.role === 'assistant' ? '自己（发言）' : '听到的内容' }}
                    </div>
                    {{ m.content }}
                  </div>
                </div>
                <div v-if="!roleView.messages.length" class="py-4 text-center text-sm text-text-dim">
                  还没有记忆消息。
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- 右：状态摘要 -->
      <aside class="w-72 shrink-0 space-y-3 overflow-y-auto p-4">
        <div class="rounded-lg bg-white px-3 py-2 text-sm shadow-sm">
          <div class="text-xs text-text-dim">状态</div>
          <div class="mt-0.5 flex items-center gap-2">
            <span class="font-medium text-text-main">{{ statusText }}</span>
            <span v-if="stageName" class="text-xs text-text-dim">· {{ stageName }}</span>
          </div>
          <div v-if="actorName" class="mt-1 text-xs text-text-dim">
            当前行动者：{{ actorName }}
            <span v-if="detail?.controller">（{{ detail.controller === 'user' ? '用户' : detail.controller === 'conductor' ? '主持人' : 'AI' }}）</span>
          </div>
          <div v-if="winnerName" class="mt-1 text-xs text-accent">胜方：{{ winnerName }}</div>
          <div v-if="detail?.verdict?.reason" class="mt-1 text-xs leading-relaxed text-text-dim">
            裁决理由：{{ detail.verdict.reason }}
          </div>
        </div>

        <div v-if="detail?.topic" class="rounded-lg bg-white px-3 py-2 text-sm shadow-sm">
          <div class="text-xs text-text-dim">辩题</div>
          <div class="mt-0.5 text-xs leading-relaxed text-text-main">{{ detail.topic }}</div>
        </div>

        <div class="rounded-lg bg-white px-3 py-2 text-sm shadow-sm">
          <div class="text-xs text-text-dim">阵营与角色</div>
          <div v-for="group in roleGroups" :key="group.id" class="mt-2">
            <div class="text-xs font-medium text-text-main">{{ group.name }}</div>
            <div
              v-for="role in group.roles"
              :key="role.id"
              class="mt-1 flex items-center justify-between text-xs"
            >
              <span class="text-text-main">
                {{ role.name }}
                <span v-if="control[role.id] === 'user'" class="text-accent">（用户）</span>
              </span>
              <span class="text-text-dim">{{ quotaText(role.id) }}</span>
            </div>
          </div>
        </div>

        <div v-if="statistics" class="rounded-lg bg-white px-3 py-2 text-sm shadow-sm">
          <div class="text-xs text-text-dim">阵营统计</div>
          <div
            v-for="(row, fid) in statistics.factions"
            :key="fid"
            class="mt-1.5 flex justify-between text-xs"
          >
            <span class="text-text-main">{{ factionName(String(fid)) }}</span>
            <span class="text-text-dim">{{ row.count }} 句 / {{ row.chars }} 字 / {{ Math.round(row.seconds) }}s</span>
          </div>
        </div>

        <div v-if="directives.length" class="rounded-lg bg-white px-3 py-2 text-sm shadow-sm">
          <div class="text-xs text-text-dim">编排指示</div>
          <div v-for="d in directives" :key="d.id" class="mt-1.5 text-xs leading-relaxed text-text-main">
            <div class="flex items-center gap-1.5">
              <span class="rounded bg-bg-hover px-1.5 py-0.5 text-[10px] text-text-dim">
                {{ directiveTarget(d.target) }} · {{ directiveExpiry(d) }}
              </span>
            </div>
            <div class="mt-0.5">{{ d.text }}</div>
          </div>
        </div>
      </aside>
    </div>
  </section>
</template>
