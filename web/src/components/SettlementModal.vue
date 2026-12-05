<script setup lang="ts">
/**
 * 结算弹窗：对局结束后展示胜方、裁决理由与双方统计，可再来一局。
 */
import { computed } from 'vue'
import { useRoomStore } from '@/stores/room'

const emit = defineEmits<{ close: []; rematch: [] }>()

const room = useRoomStore()

const stats = computed(() => room.statistics)
const winnerName = computed(() => {
  if (!room.winner) return '无'
  const f = room.factions.find((x) => x.id === room.winner)
  return f?.name ?? room.winner
})
const factionRows = computed(() => {
  if (!stats.value) return []
  return room.factions.map((f) => ({
    id: f.id,
    name: f.name,
    ...(stats.value!.factions[f.id] ?? { count: 0, chars: 0, seconds: 0 }),
  }))
})
</script>

<template>
  <div class="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-6">
    <div class="w-[26rem] overflow-hidden rounded-xl bg-white shadow-2xl">
      <div class="border-b border-border-subtle px-5 py-4 text-center">
        <div class="text-xs text-text-dim">本场结束</div>
        <div class="mt-1 text-lg font-semibold text-text-main">
          胜方：{{ winnerName }}
        </div>
        <div v-if="stats?.verdictReason" class="mt-1.5 text-xs leading-relaxed text-text-dim">
          {{ stats.verdictReason }}
        </div>
      </div>
      <div v-if="stats" class="px-5 py-3">
        <table class="w-full text-sm">
          <thead>
            <tr class="text-left text-xs text-text-dim">
              <th class="py-1 font-normal">阵营</th>
              <th class="py-1 text-right font-normal">发言数</th>
              <th class="py-1 text-right font-normal">字数</th>
              <th class="py-1 text-right font-normal">用时</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in factionRows" :key="row.id">
              <td class="py-1 text-text-main">
                {{ row.name }}
                <span v-if="room.winner === row.id" class="text-accent">✦</span>
              </td>
              <td class="py-1 text-right text-text-dim">{{ row.count }}</td>
              <td class="py-1 text-right text-text-dim">{{ row.chars }}</td>
              <td class="py-1 text-right text-text-dim">{{ Math.round(row.seconds) }}s</td>
            </tr>
          </tbody>
        </table>
      </div>
      <div class="flex justify-end gap-2 border-t border-border-subtle px-5 py-3">
        <button
          type="button"
          class="rounded-md border border-border-subtle px-3 py-1.5 text-sm text-text-main transition hover:bg-bg-hover"
          @click="emit('close')"
        >
          关闭
        </button>
        <button
          type="button"
          class="rounded-md bg-accent px-3 py-1.5 text-sm text-white transition hover:opacity-90"
          @click="emit('rematch')"
        >
          再来一局
        </button>
      </div>
    </div>
  </div>
</template>
