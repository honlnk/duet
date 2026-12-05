<script setup lang="ts">
/**
 * 对局列表（路由 /games）：只显示游戏名称，带状态徽标；已结束的可删除（需确认）。
 */
import { onMounted, ref } from 'vue'
import { deleteGame, listGames } from '@/services/api'
import type { GameListItem } from '@/types/api'

const games = ref<GameListItem[]>([])
const loading = ref(true)
const confirmingId = ref('')

const STATUS_TEXT: Record<string, string> = {
  pending: '待开始',
  running: '进行中',
  paused: '已暂停',
  ended: '已结束',
}

// 列表不带阵营表，内置辩论阵营直接映射（自定义玩法回退显示原 id）
const FACTION_NAMES: Record<string, string> = { pro: '正方', con: '反方' }
const factionName = (id: string) => FACTION_NAMES[id] ?? id

async function refresh() {
  try {
    games.value = (await listGames()).games
  } finally {
    loading.value = false
  }
}

onMounted(refresh)

async function remove(gameId: string) {
  try {
    await deleteGame(gameId)
  } finally {
    confirmingId.value = ''
    await refresh()
  }
}
</script>

<template>
  <section class="flex min-w-0 flex-1 flex-col bg-bg">
    <header class="flex h-12 shrink-0 items-center border-b border-border-subtle px-4">
      <h1 class="text-base font-semibold text-text-main">对局列表</h1>
      <router-link to="/" class="ml-auto text-sm text-text-dim transition hover:text-text-main">
        返回小屋
      </router-link>
    </header>
    <div class="flex-1 overflow-y-auto p-4">
      <p v-if="loading" class="py-8 text-center text-sm text-text-dim">加载中…</p>
      <p v-else-if="!games.length" class="py-8 text-center text-sm text-text-dim">
        还没有任何对局——回小屋从游戏库开一场。
      </p>
      <ul v-else class="mx-auto max-w-xl space-y-2">
        <li
          v-for="g in games"
          :key="g.id"
          class="flex items-center gap-3 rounded-lg border border-border-subtle bg-white px-3 py-2.5"
        >
          <router-link :to="`/games/${g.id}`" class="min-w-0 flex-1">
            <div class="truncate text-sm font-medium text-text-main">
              {{ g.name }}
              <span v-if="g.current" class="ml-1 rounded bg-accent/10 px-1.5 py-0.5 text-xs text-accent">
                当前
              </span>
            </div>
            <div class="mt-0.5 flex items-center gap-2 text-xs text-text-dim">
              <span
                class="rounded px-1.5 py-0.5"
                :class="g.status === 'ended' ? 'bg-bg-hover' : 'bg-accent/10 text-accent'"
              >
                {{ STATUS_TEXT[g.status] ?? g.status }}
              </span>
              <span v-if="g.winner">胜方 {{ factionName(g.winner) }}</span>
              <span>{{ new Date(g.updatedAt * 1000).toLocaleString() }}</span>
            </div>
          </router-link>
          <button
            v-if="g.status === 'ended' && confirmingId !== g.id"
            type="button"
            class="shrink-0 rounded-md px-2 py-1 text-xs text-text-dim transition hover:bg-bg-hover hover:text-danger"
            @click="confirmingId = g.id"
          >
            删除
          </button>
          <template v-if="confirmingId === g.id">
            <span class="shrink-0 text-xs text-text-dim">确认删除？</span>
            <button
              type="button"
              class="shrink-0 rounded-md bg-danger px-2 py-1 text-xs text-white"
              @click="remove(g.id)"
            >
              删除
            </button>
            <button
              type="button"
              class="shrink-0 rounded-md border border-border-subtle px-2 py-1 text-xs text-text-main"
              @click="confirmingId = ''"
            >
              取消
            </button>
          </template>
        </li>
      </ul>
    </div>
  </section>
</template>
