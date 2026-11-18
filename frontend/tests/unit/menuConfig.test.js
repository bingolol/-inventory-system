import { describe, it, expect } from 'vitest'
import { companyMenu, personalMenu, adminMenu, flattenMenuEntries, filterMenuByRole } from '../../src/composables/menuConfig'
import { menuIcons } from '../../src/constants/menuIcons'

// 菜单配置是侧栏与路由表的唯一来源，这里只测配置这份"外部契约"：
// 路径、标题、图标、视图是否完整且互相一致，不测渲染与路由行为。
const viewModules = import.meta.glob('../../src/views/*.vue')
const viewNames = new Set(Object.keys(viewModules).map(p => p.replace('../../src/views/', '').replace('.vue', '')))

const companyEntries = flattenMenuEntries(companyMenu)
const personalEntries = flattenMenuEntries(personalMenu)

describe('菜单单一配置', () => {
  it('公司账本 6 个一级入口共 23 个叶子，个人账本 1 个入口', () => {
    expect(companyMenu).toHaveLength(6)
    // 叶子 = 工作台 1 + 收件箱 1 + 日常记账 6 + 资金与对账 4 + 库存与往来 3 + 报表与办税 8
    expect(companyEntries).toHaveLength(23)
    expect(personalEntries).toHaveLength(1)
  })

  it('一级入口顺序符合定案的信息架构', () => {
    expect(companyMenu.map(item => item.title))
      .toEqual(['工作台', '收件箱', '日常记账', '资金与对账', '库存与往来', '报表与办税'])
    expect(companyMenu.map(item => item.key))
      .toEqual(['workbench', 'inbox', 'daily', 'funds', 'stock', 'reports'])
  })

  it('规则库挂在管理维护 adminMenu 且 tab 为 rules', () => {
    const entry = adminMenu.children.find(item => item.path === '/knowledge-rules')
    expect(entry).toMatchObject({
      path: '/knowledge-rules', title: '规则库', tab: 'rules',
    })
    expect(adminMenu.children.map(item => item.path)).toContain('/logs')
  })

  it('各账本内路径唯一且以 / 开头（两套账本可共用页面）', () => {
    for (const entries of [companyEntries, personalEntries]) {
      const paths = entries.map(e => e.path)
      for (const path of paths) expect(path.startsWith('/')).toBe(true)
      expect(new Set(paths).size).toBe(paths.length)
    }
  })

  it('每个入口都有非空标题、图标和视图，视图文件真实存在', () => {
    for (const entry of [...companyEntries, ...personalEntries]) {
      expect(entry.title, `${entry.path} 缺少标题`).toBeTruthy()
      expect(entry.icon, `${entry.path} 缺少图标`).toBeTruthy()
      expect(entry.view, `${entry.path} 缺少视图`).toBeTruthy()
      expect(viewNames.has(entry.view), `${entry.path} 引用了不存在的视图 ${entry.view}`).toBe(true)
    }
  })

  it('分组都有子项且分组标题唯一', () => {
    const groups = companyMenu.filter(item => item.children)
    expect(groups.length).toBeGreaterThan(0)
    const titles = groups.map(g => g.title)
    expect(new Set(titles).size).toBe(titles.length)
    for (const group of groups) expect(group.children.length).toBeGreaterThan(0)
  })

  it('文案已统一：不存在页内标题覆盖字段', () => {
    for (const entry of [...companyEntries, ...personalEntries]) {
      expect(entry.routeTitle, `${entry.path} 仍保留 routeTitle 覆盖，文案应以菜单名为唯一来源`).toBeUndefined()
    }
  })

  it('菜单项与分组的图标名都已接入渲染映射', () => {
    for (const entry of [...companyEntries, ...personalEntries]) {
      expect(menuIcons[entry.icon], `${entry.path} 的图标 ${entry.icon} 未接入 constants/menuIcons.js 渲染映射`).toBeTruthy()
    }
    for (const group of companyMenu.filter(item => item.children)) {
      expect(menuIcons[group.icon], `分组「${group.title}」的图标 ${group.icon} 未接入渲染映射`).toBeTruthy()
    }
  })

  it('徽标声明唯一且落在资料收件箱入口', () => {
    const badged = [...companyEntries, ...personalEntries].filter(e => e.badge)
    expect(badged).toHaveLength(1)
    expect(badged[0]).toMatchObject({ path: '/intake', badge: 'intake-pending' })
  })

  it('用户管理在 adminMenu.children 且标记 adminOnly', () => {
    const entry = adminMenu.children.find(item => item.path === '/users')
    expect(entry).toMatchObject({
      path: '/users', title: '用户管理', adminOnly: true,
    })
    // 侧栏入口（一级节点与展平叶子，含个人账本）不得标 adminOnly，按角色收口只发生在管理维护
    const sidebarEntries = [...companyMenu, ...companyEntries, ...personalEntries]
    expect(sidebarEntries.filter(e => e.adminOnly)).toEqual([])
  })

  it('filterMenuByRole：companyMenu 无 adminOnly，普通用户与管理员同构', () => {
    expect(flattenMenuEntries(filterMenuByRole(companyMenu, 'admin'))).toHaveLength(23)
    expect(flattenMenuEntries(filterMenuByRole(companyMenu, 'user'))).toHaveLength(23)
  })

  it('filterMenuByRole：adminMenu 普通用户滤掉 backup/users，管理员看全量', () => {
    const asUser = filterMenuByRole([adminMenu], 'user')
    expect(asUser[0].children.map(c => c.tab)).toEqual(['account', 'rules', 'logs'])

    const asAdmin = filterMenuByRole([adminMenu], 'admin')
    expect(asAdmin[0].children).toHaveLength(5)
  })

  // 护栏 G-NAV-3：一级入口点了必须能落到真实页面——要么 path 本身是叶子（路由表会注册），
  // 要么是待落地页的一级入口（T1.3 票为 LANDING_KEYS 里的 key 建落地页）。
  it('每个一级入口都能落到真实页面（不许指向不存在的路径）', () => {
    const routerPaths = new Set([...companyEntries, ...personalEntries, ...adminMenu.children].map(e => e.path))
    const LANDING_KEYS = new Set(['daily', 'funds', 'stock', 'reports'])
    for (const section of companyMenu) {
      expect(section.path.startsWith('/')).toBe(true)
      expect(routerPaths.has(section.path) || LANDING_KEYS.has(section.key),
        '一级入口 ' + section.key + ' 的 path ' + section.path + ' 既不是叶子也没有落地页').toBe(true)
    }
  })

  // 护栏 G-NAV-2：一级 path 不与自己的二级条目重名，否则二级导航自我循环。
  it('一级 path 不与自己的二级条目重名（否则二级导航自我循环）', () => {
    for (const section of [...companyMenu, adminMenu].filter(s => s.children)) {
      expect(section.children.map(c => c.path)).not.toContain(section.path)
    }
  })
})
