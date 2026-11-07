import { describe, it, expect } from 'vitest'
import { companyMenu, personalMenu, flattenMenuEntries, filterMenuByRole } from '../../src/composables/menuConfig'
import { menuIcons } from '../../src/constants/menuIcons'

// 菜单配置是侧栏与路由表的唯一来源，这里只测配置这份"外部契约"：
// 路径、标题、图标、视图是否完整且互相一致，不测渲染与路由行为。
const viewModules = import.meta.glob('../../src/views/*.vue')
const viewNames = new Set(Object.keys(viewModules).map(p => p.replace('../../src/views/', '').replace('.vue', '')))

const companyEntries = flattenMenuEntries(companyMenu)
const personalEntries = flattenMenuEntries(personalMenu)

describe('菜单单一配置', () => {
  it('公司账本菜单包含全部 26 个入口', () => {
    expect(companyEntries).toHaveLength(26)
  })

  it('规则库入口挂在报表与税务分组', () => {
    const group = companyMenu.find(item => item.title === '报表与税务')
    const entry = group.children.find(item => item.path === '/knowledge-rules')
    expect(entry).toMatchObject({
      path: '/knowledge-rules', title: '规则库', view: 'KnowledgeRules',
    })
    expect(group.children.map(item => item.path)).toContain('/report-filling')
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

  it('分组顺序与首项符合定案的信息架构', () => {
    // bigboss 2026-10-25 定案：业务处理 → 报表与税务 → 财务核算 → 基础数据 → 系统管理
    const groupTitles = companyMenu.filter(item => item.children).map(g => g.title)
    expect(groupTitles).toEqual(['业务处理', '报表与税务', '财务核算', '基础数据', '系统管理'])
    const firstGroup = companyMenu.find(item => item.children)
    expect(firstGroup.children[0]).toMatchObject({ path: '/intake', title: '资料收件箱' })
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

  it('用户管理入口挂在系统管理分组且标记 adminOnly', () => {
    const group = companyMenu.find(item => item.title === '系统管理')
    expect(group.children.find(item => item.path === '/users')).toMatchObject({
      path: '/users', title: '用户管理', view: 'UsersManage', adminOnly: true,
    })
    // 其余入口不得顺手标 adminOnly（本期只有用户管理按角色收口）
    const others = [...companyEntries, ...personalEntries].filter(e => e.path !== '/users')
    expect(others.filter(e => e.adminOnly)).toEqual([])
  })

  it('filterMenuByRole：管理员看全量，普通用户滤掉 adminOnly 入口', () => {
    const asAdmin = filterMenuByRole(companyMenu, 'admin')
    expect(flattenMenuEntries(asAdmin)).toHaveLength(26)

    const asUser = filterMenuByRole(companyMenu, 'user')
    const userPaths = flattenMenuEntries(asUser).map(e => e.path)
    expect(userPaths).toHaveLength(25)
    expect(userPaths).not.toContain('/users')
    expect(userPaths).toContain('/logs')
    expect(userPaths).toContain('/backup')
    // 过滤后分组不残留空壳
    const sysGroup = asUser.find(item => item.title === '系统管理')
    expect(sysGroup.children.map(c => c.path)).toEqual(['/logs', '/backup'])
  })
})

