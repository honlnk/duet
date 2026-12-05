<script setup lang="ts">
/**
 * 角色库弹窗：只读展示内置辩手角色（形象、风格）。
 */
import { onMounted, ref } from 'vue'
import { listLibraryCharacters } from '@/services/api'
import type { CharacterPreset } from '@/types/api'

const emit = defineEmits<{ close: [] }>()

const characters = ref<CharacterPreset[]>([])
const loading = ref(true)

const materialUrl = (id: string) => `/api/materials/${encodeURIComponent(id)}/file`

onMounted(async () => {
  try {
    characters.value = (await listLibraryCharacters()).characters
  } finally {
    loading.value = false
  }
})
</script>

<template>
  <div class="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-6" @click.self="emit('close')">
    <div class="flex max-h-[32rem] w-[34rem] flex-col overflow-hidden rounded-xl bg-white shadow-2xl">
      <div class="flex items-center justify-between border-b border-border-subtle px-4 py-3">
        <h2 class="text-base font-semibold text-text-main">角色库</h2>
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
      <div class="flex-1 overflow-y-auto p-3">
        <p v-if="loading" class="px-1 py-6 text-center text-sm text-text-dim">加载中…</p>
        <p v-else-if="!characters.length" class="px-1 py-6 text-center text-sm text-text-dim">角色库还是空的。</p>
        <div v-else class="grid grid-cols-2 gap-2">
          <div
            v-for="c in characters"
            :key="c.id"
            class="flex items-center gap-3 rounded-lg border border-border-subtle px-3 py-2"
          >
            <img
              :src="materialUrl(c.materialId)"
              :alt="c.name"
              class="h-14 w-12 shrink-0 object-contain"
            />
            <div class="min-w-0">
              <div class="truncate text-sm font-medium text-text-main">{{ c.name }}</div>
              <div class="mt-0.5 line-clamp-2 text-xs text-text-dim">{{ c.style }}</div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
