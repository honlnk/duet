<script setup lang="ts">
/**
 * 对局详情（路由 /games/:id）
 *
 * 左侧按阶段分组的事件与聊天；右侧当前阶段、阵营、余额与结果。
 * 阶段 0 为空壳。
 */
defineProps<{ id: string }>()
</script>

<template>
  <section class="flex min-w-0 flex-1 flex-col items-center justify-center gap-3 bg-bg">
    <h1 class="text-lg font-semibold text-text-main">对局详情</h1>
    <p class="text-sm text-text-dim">对局 {{ id }} 不存在或仍在建设中。</p>
  </section>
</template>
