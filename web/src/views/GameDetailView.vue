<script setup lang="ts">
/**
 * 对局详情（路由 /games/:id）：左侧事件流（按类型可读化），右侧状态摘要。
 * 活跃对局取实时快照，已归档对局取落库事件。
 */
import { computed, onMounted, ref } from 'vue'
import { getGameDetail } from '@/services/api'
import type { RoomEvent } from '@/types/api'

const props = defineProps<{ id: string }>()

const detail = ref<Record<string, any> | null>(null)
const loading = ref(true)
const missing = ref(false)

const events = computed<RoomEvent[]>(() => (detail.value?.events as RoomEvent[]) ?? [])

function eventLine(e: RoomEvent): { time: string; text: string } {
  const time = new Date(e.ts * 1000).toLocaleTimeString()
  const p = e.payload ?? {}
  switch (e.type) {
    case 'game_started':
      return { time, text: '比赛开始' }
    case 'stage_entered':
      return { time, text: `进入阶段：${p.name ?? p.stage}` }
    case 'host_message':
      return { time, text: `主持人：${p.text ?? ''}` }
    case 'speech':
      return { time, text: `${p.roleName ?? e.source}：${p.text ?? ''}` }
    case 'next_assigned':
      return { time, text: `指定下一位发言者：${p.roleId ?? ''}` }
    case 'quota_reminder':
      return { time, text: `额度提醒：${p.roleId ?? ''} 剩余不足 ${p.leftSec ?? ''} 秒` }
    case 'verdict_proposed':
      return { time, text: `裁决提案：${p.winner ?? ''}（${p.reason ?? ''}）` }
    case 'verdict_confirmed':
      return { time, text: `裁决确认：${p.winner ?? ''}` }
    case 'verdict_rejected':
      return { time, text: `裁决被否决${p.note ? `：${p.note}` : ''}` }
    case 'game_ended':
      return { time, text: `比赛结束（${p.reason ?? '正常结束'}）` }
    case 'takeover':
      return {
        time,
        text:
          p.controller === 'ai'
            ? `${p.role ?? ''} 交还 AI`
            : `${p.role ?? ''} 被用户接管`,
      }
    case 'release':
      return { time, text: `${p.role ?? ''} 交还 AI` }
    case 'paused':
      return { time, text: `对局暂停（${p.reason ?? ''}）` }
    case 'resumed':
      return { time, text: '对局恢复' }
    default:
      return { time, text: e.type }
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
        {{ detail?.gameName ?? detail?.presetName ?? '对局详情' }}
      </h1>
      <span v-if="detail?.status" class="rounded bg-bg-hover px-2 py-0.5 text-xs text-text-dim">
        {{ detail.status }}
      </span>
    </header>
    <div v-if="loading" class="flex-1 py-8 text-center text-sm text-text-dim">加载中…</div>
    <div v-else-if="missing" class="flex-1 py-8 text-center text-sm text-text-dim">对局不存在。</div>
    <div v-else class="flex min-h-0 flex-1">
      <!-- 左：事件流 -->
      <div class="min-w-0 flex-1 overflow-y-auto border-r border-border-subtle p-4">
        <ul class="mx-auto max-w-2xl space-y-1.5">
          <li v-for="e in events" :key="e.seq" class="flex gap-2 text-sm">
            <span class="shrink-0 pt-0.5 text-xs text-text-dim">{{ eventLine(e).time }}</span>
            <span class="min-w-0 flex-1 text-text-main">{{ eventLine(e).text }}</span>
          </li>
          <li v-if="!events.length" class="py-6 text-center text-sm text-text-dim">还没有事件。</li>
        </ul>
      </div>
      <!-- 右：状态摘要 -->
      <aside class="w-64 shrink-0 space-y-3 overflow-y-auto p-4">
        <div v-if="detail?.winner" class="rounded-lg bg-white px-3 py-2 text-sm shadow-sm">
          <div class="text-xs text-text-dim">胜方</div>
          <div class="mt-0.5 font-medium text-text-main">{{ detail.winner }}</div>
        </div>
        <div v-if="detail?.statistics" class="rounded-lg bg-white px-3 py-2 text-sm shadow-sm">
          <div class="text-xs text-text-dim">阵营统计</div>
          <div
            v-for="(row, fid) in (detail.statistics as any).factions"
            :key="fid"
            class="mt-1.5 flex justify-between text-xs"
          >
            <span class="text-text-main">{{ fid }}</span>
            <span class="text-text-dim">{{ row.count }} 句 / {{ row.chars }} 字 / {{ Math.round(row.seconds) }}s</span>
          </div>
        </div>
        <div v-if="detail?.topic" class="rounded-lg bg-white px-3 py-2 text-sm shadow-sm">
          <div class="text-xs text-text-dim">辩题</div>
          <div class="mt-0.5 text-xs leading-relaxed text-text-main">{{ detail.topic }}</div>
        </div>
      </aside>
    </div>
  </section>
</template>
