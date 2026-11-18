import { createRouter, createWebHistory } from 'vue-router'
import { useAuthStore } from '../stores/auth'
import { companyMenu, personalMenu, flattenMenuEntries } from '../composables/menuConfig'

const views = import.meta.glob('../views/*.vue')

function viewComponent(view) {
  const load = views[`../views/${view}.vue`]
  if (!load) throw new Error(`菜单配置引用了不存在的视图：${view}（请检查 menuConfig.js 的 view 字段）`)
  return load
}

const toRoute = (entry) => ({
  path: entry.path,
  name: entry.view,
  component: viewComponent(entry.view),
  meta: { title: entry.title, desc: entry.desc ?? '', adminOnly: !!entry.adminOnly },
})

// 两套账本共用部分页面（如操作日志、数据备份），按路径去重，公司账本定义优先
const seenPaths = new Set()
const menuRoutes = []
for (const entry of [...flattenMenuEntries(companyMenu), ...flattenMenuEntries(personalMenu)]) {
  if (seenPaths.has(entry.path)) continue
  seenPaths.add(entry.path)
  menuRoutes.push(toRoute(entry))
}

const routes = [
  { path: '/login', name: 'Login', component: () => import('../views/Login.vue'), meta: { title: '登录' } },
  ...menuRoutes,
  // ── 历史旧路径跳转（保留旧书签可用，勿删）──
  { path: '/suppliers', redirect: '/partners?tab=suppliers' },
  { path: '/customers', redirect: '/partners' },
  { path: '/products', redirect: '/inventory-goods' },
  { path: '/inventory', redirect: '/inventory-goods?tab=inventory' },
  { path: '/receipts', redirect: '/funds/transactions' },
  { path: '/payments', redirect: '/funds/transactions' },
  { path: '/expenses', redirect: '/expense-outlay' },
  { path: '/personal-advances', redirect: '/expense-outlay?tab=advances' },
  { path: '/finance/journal/moves', redirect: '/finance/books' },
  { path: '/finance/reports/trial-balance', redirect: '/finance/books?tab=trial' },
  { path: '/reconciliations', redirect: '/finance/receivable/aging' },
  { path: '/tax-report', redirect: '/period-end-tax' },
  { path: '/period-close', redirect: '/period-end-tax?tab=close' },
  // ── 临时桥：一级入口 path 的中间态落点，T1.3 落地页合并时由该票拆除 ──
  { path: '/daily', redirect: '/supply-chain' },
  { path: '/funds', redirect: '/funds/transactions' },
  { path: '/stock', redirect: '/inventory-goods' },
  { path: '/reports', redirect: '/financial-overview' },
  // ── 404 ──
  { path: '/:pathMatch(.*)*', name: 'NotFound', redirect: '/' },
]

const router = createRouter({
  history: createWebHistory(),
  routes
})

router.beforeEach(async (to) => {
  document.title = `${to.meta.title || '进销存'} - 进销存管理系统`
  if (to.name !== 'Login') {
    const auth = useAuthStore()
    if (!auth.isLoggedIn) {
      const refreshed = auth.refreshToken ? await auth.refresh() : false
      if (!refreshed) {
        return '/login'
      }
    }
    // 管理员专属页面：前端先挡一层，后端接口仍以 403 为准
    if (to.meta.adminOnly && auth.role !== 'admin') {
      return '/'
    }
  }
})

export default router
