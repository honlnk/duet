/**
 * 路由配置（v3 四个路由：小屋、对局列表、对局详情、服务设置）。
 *
 * 用 createWebHistory：刷新 / 前进后退都能恢复。
 * 后端 SPA fallback（server/src/duet_langgraph/main.py）已把非 /api 的 GET 回退到 index.html。
 */
import { createRouter, createWebHistory } from 'vue-router'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    {
      path: '/',
      name: 'room',
      component: () => import('@/views/RoomView.vue'),
    },
    {
      path: '/games',
      name: 'game-list',
      component: () => import('@/views/GameListView.vue'),
    },
    {
      path: '/games/:id',
      name: 'game-detail',
      component: () => import('@/views/GameDetailView.vue'),
      props: true,
    },
    {
      path: '/settings',
      name: 'settings',
      component: () => import('@/views/SettingsView.vue'),
    },
    // 兜底：未知路径回到小屋
    { path: '/:pathMatch(.*)*', redirect: '/' },
  ],
})

export default router
