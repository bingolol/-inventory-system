import { createRouter, createWebHistory } from 'vue-router'
import { useAuthStore } from '../stores/auth'
import { reportUiContext } from '../utils/uiContext'
import { companyMenu, personalMenu, flattenMenuEntries } from '../composables/menuConfig'

const views = import.meta.glob('../views/*.vue')

function viewComponent(view) {
  const load = views[`../views/${view}.vue`]
  if (!load) throw new Error(`菜单配置引用了不存在的视图：${view}（请检查 menuConfig.js 的 view 字段）`)
  return load
}

// 落地页视图注册：import.meta.glob 静态可分析，字符串拼接的动态 import Vite 不生成
// context 模块，构建产物里没有落地页 chunk，运行时导航 404 退回首页（e2e 门禁实抓）。
const landingViews = import.meta.glob('../views/landings/*.vue')
function landingComponent(view) {
  const load = landingViews[`../views/landings/${view}.vue`]
  if (!load) throw new Error(`落地页引用了不存在的视图：${view}（请检查 LANDING 映射）`)
  return load
}

const toRoute = (entry) => ({
  path: entry.path,
  name: entry.view,
  component: viewComponent(entry.view),
  meta: { title: entry.title, desc: entry.desc ?? '', adminOnly: !!entry.adminOnly },
})

// 一级入口的落地页：只跳到首个二级页，不承载业务逻辑
const LANDING = { daily: 'DailyLanding', funds: 'FundsLanding', stock: 'StockLanding', reports: 'ReportsLanding' }

// 两套账本共用部分页面（如操作日志、数据备份），按路径去重，公司账本定义优先
const seenPaths = new Set()
const menuRoutes = []
for (const entry of flattenMenuEntries(companyMenu)) {
  if (seenPaths.has(entry.path)) continue
  seenPaths.add(entry.path)
  menuRoutes.push(toRoute(entry))
}
// 落地页路由：path 取一级节点的 path，component 按 LANDING 映射
for (const section of companyMenu) {
  const view = LANDING[section.key]
  if (!view) continue
  menuRoutes.push({ path: section.path, name: view,
    component: landingComponent(view),
    meta: { title: section.title, desc: '', section: section.key } })
}
for (const entry of flattenMenuEntries(personalMenu)) {
  if (seenPaths.has(entry.path)) continue
  seenPaths.add(entry.path)
  menuRoutes.push(toRoute(entry))
}
// 管理维护：adminMenu.children 是 /admin 页内的 tab，不单独注册路由；
// 它们的 path 只作为旧地址出现在下面的重定向表里。少了这一条 /admin 就打不开。
menuRoutes.push({ path: '/admin', name: 'AdminMaintenance',
  component: () => import('../views/AdminMaintenance.vue'),
  meta: { title: '管理维护', desc: '账本设置 · 规则库 · 日志 · 备份 · 用户 · 连接诊断' } })

const routes = [
  { path: '/login', name: 'Login', component: () => import('../views/Login.vue'), meta: { title: '登录' } },
  ...menuRoutes,
  // ── 历史旧路径跳转（保留旧书签可用，勿删）──
  { path: '/suppliers', redirect: '/partners?tab=suppliers' },
  { path: '/customers', redirect: '/partners' },
  { path: '/products', redirect: '/inventory-goods' },
  { path: '/inventory', redirect: '/inventory-goods?tab=inventory' },
  { path: '/receipts', redirect: '/funds/transactions' },
  { path: '/payments', redirect: '/funds/transactions?tab=payment' },
  { path: '/expenses', redirect: '/expense-outlay' },
  { path: '/finance/journal/moves', redirect: '/finance/books' },
  { path: '/finance/reports/trial-balance', redirect: '/finance/books?tab=trial' },
  { path: '/reconciliations', redirect: '/finance/receivable/aging' },
  { path: '/tax-report', redirect: '/period-end-tax' },
  { path: '/period-close', redirect: '/period-end-tax?tab=close' },
  { path: '/dashboard', redirect: '/' },
  // 管理维护：旧页面路径统一进 /admin 的对应 tab（与 adminMenu.children 的 tab 一一对应）
  { path: '/account-settings', redirect: '/admin?tab=account' },
  { path: '/knowledge-rules', redirect: '/admin?tab=rules' },
  { path: '/logs', redirect: '/admin?tab=logs' },
  { path: '/backup', redirect: '/admin?tab=backup' },
  { path: '/users', redirect: '/admin?tab=users' },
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

router.afterEach((to) => {
  // 把「用户此刻在哪个页面」告诉后端，AI 通过 MCP 的 get_ui_context 读取。
  // 静默失败：界面状态只是给 AI 的默认值，不影响用户操作。
  if (to.name === 'Login') return
  reportUiContext({ route: to.fullPath, title: to.meta.title || '' })
})

export default router
