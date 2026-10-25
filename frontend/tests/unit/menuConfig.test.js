import { describe, it, expect } from 'vitest'
import { companyMenu, personalMenu, flattenMenuEntries } from '../../src/composables/useMenuConfig'

// 菜单配置是侧栏与路由表的唯一来源，这里只测配置这份"外部契约"：
// 路径、标题、图标、视图是否完整且互相一致，不测渲染与路由行为。
const viewModules = import.meta.glob('../../src/views/*.vue')
const viewNames = new Set(Object.keys(viewModules).map(p => p.replace('../../src/views/', '').replace('.vue', '')))

const companyEntries = flattenMenuEntries(companyMenu)
const personalEntries = flattenMenuEntries(personalMenu)

describe('菜单单一配置', () => {
  it('公司账本菜单包含全部 21 个入口', () => {
    expect(companyEntries).toHaveLength(21)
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

  it('带 routeTitle 覆盖的入口只允许出现在历史文案不一致处', () => {
    // 文案统一（T2）后该清单应为空，届时删除本用例与 routeTitle 字段
    const allowed = new Set(['/sales-customers', '/supply-chain', '/invoices', '/expense-outlay', '/personal'])
    for (const entry of [...companyEntries, ...personalEntries]) {
      if (entry.routeTitle) expect(allowed.has(entry.path), `${entry.path} 出现未登记的 routeTitle`).toBe(true)
    }
  })
})
