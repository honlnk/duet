<script setup lang="ts">
/**
 * 服务设置（路由 /settings）
 *
 * 四类服务连接的增删改查与测试；音色目录与试听。
 * 承接自阶段 1 的服务设置面板（阶段 0 由模态 tab 迁为独立路由）。
 */
import AppLogo from '@/components/AppLogo.vue'
import ServiceConnectionsPanel from '@/components/ServiceConnectionsPanel.vue'
</script>

<template>
  <section class="flex min-w-0 flex-1 flex-col bg-bg">
    <header
      class="flex shrink-0 items-center gap-2 border-b border-border-subtle px-4 py-3"
    >
      <AppLogo :size="22" />
      <h1 class="text-base font-semibold text-text-main">服务设置</h1>
    </header>
    <div class="min-h-0 flex-1 overflow-y-auto p-5">
      <div class="mx-auto max-w-3xl">
        <ServiceConnectionsPanel />
      </div>
    </div>
  </section>
</template>
