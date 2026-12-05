<script setup lang="ts">
/**
 * 应用根布局（v3 最小骨架）
 *
 * 顶部：品牌 + 四个路由的导航（小屋、对局列表、服务设置）。
 * 内容区交给 router-view。
 */
import { useRoute } from 'vue-router'
import { computed } from 'vue'
import AppLogo from '@/components/AppLogo.vue'

const route = useRoute()

const navs = [
  { name: 'room', label: '小屋', to: '/' },
  { name: 'game-list', label: '对局列表', to: '/games' },
  { name: 'settings', label: '服务设置', to: '/settings' },
] as const

const activeName = computed(() => route.name)
</script>

<template>
  <div class="flex h-full flex-col bg-bg text-text-main">
    <header
      class="flex h-12 shrink-0 items-center gap-4 border-b border-border-subtle px-4"
    >
      <div class="flex items-center gap-2 text-accent">
        <AppLogo :size="22" />
        <span class="text-sm font-semibold text-text-main">AI 陪玩小屋</span>
      </div>
      <nav class="flex items-center gap-1">
        <router-link
          v-for="item in navs"
          :key="item.name"
          :to="item.to"
          class="rounded-md px-2.5 py-1 text-sm transition-colors"
          :class="
            activeName === item.name
              ? 'bg-bg-hover font-medium text-text-main'
              : 'text-text-dim hover:bg-bg-hover hover:text-text-main'
          "
        >
          {{ item.label }}
        </router-link>
      </nav>
    </header>
    <main class="flex min-h-0 flex-1">
      <router-view />
    </main>
  </div>
</template>
