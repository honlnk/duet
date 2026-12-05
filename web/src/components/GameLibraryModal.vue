<script setup lang="ts">
/**
 * 游戏库弹窗：内置玩法预设列表，选中即创建待开始对局并切换。
 */
import { onMounted, ref } from 'vue'
import { createGame, listLibraryPresets } from '@/services/api'
import type { GamePreset } from '@/types/api'

const emit = defineEmits<{ close: []; chosen: [gameId: string] }>()

const presets = ref<GamePreset[]>([])
const loading = ref(true)
const creating = ref('')
const error = ref('')

onMounted(async () => {
  try {
    presets.value = (await listLibraryPresets()).presets
  } finally {
    loading.value = false
  }
})

async function choose(presetId: string) {
  creating.value = presetId
  error.value = ''
  try {
    const res = await createGame(presetId)
    emit('chosen', res.gameId)
  } catch (e) {
    error.value = e instanceof Error && e.message.trim() ? e.message : '创建失败，请重试'
  } finally {
    creating.value = ''
  }
}
</script>

<template>
  <div class="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-6" @click.self="emit('close')">
    <div class="flex max-h-[32rem] w-[30rem] flex-col overflow-hidden rounded-xl bg-white shadow-2xl">
      <div class="flex items-center justify-between border-b border-border-subtle px-4 py-3">
        <h2 class="text-base font-semibold text-text-main">游戏库</h2>
        <button
          type="button"
          class="rounded-md p-1 text-text-dim transition hover:bg-bg-hover hover:text-text-main"
          @click="emit('close')"
        >
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round">
            <line x1="6" y1="6" x2="18" y2="18" />
            <line x1="18" y1="6" x2="6" y2="18" />
          </svg>
        </button>
      </div>
      <p
        v-if="error"
        role="alert"
        class="border-b border-danger/20 bg-danger/10 px-4 py-2 text-xs leading-relaxed text-danger"
      >
        {{ error }}
      </p>
      <div class="flex-1 overflow-y-auto p-3">
        <p v-if="loading" class="px-1 py-6 text-center text-sm text-text-dim">加载中…</p>
        <p v-else-if="!presets.length" class="px-1 py-6 text-center text-sm text-text-dim">游戏库还是空的。</p>
        <button
          v-for="p in presets"
          :key="p.id"
          type="button"
          class="mb-2 block w-full rounded-lg border border-border-subtle px-3 py-2.5 text-left transition hover:border-accent hover:bg-bg-hover disabled:opacity-60"
          :disabled="!!creating"
          @click="choose(p.id)"
        >
          <div class="text-sm font-medium text-text-main">
            {{ p.name }}
            <span v-if="creating === p.id" class="ml-1 text-xs text-accent">创建中…</span>
          </div>
          <div class="mt-0.5 line-clamp-2 text-xs text-text-dim">{{ p.intro }}</div>
          <div class="mt-1 text-xs text-text-dim">辩题：{{ p.topic }}</div>
        </button>
      </div>
    </div>
  </div>
</template>
