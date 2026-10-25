import { describe, it, expect } from 'vitest'
import { matchMenuPath } from '../../src/utils/menuActive'

describe('matchMenuPath 侧栏高亮匹配', () => {
  // 含互为前缀的构造用例：/finance/reports 与 /finance/reports/tax 当前菜单不存在，
  // 专门用来锁"精确优先、互前缀不双亮"的机制
  const paths = ['/', '/finance/books', '/finance/reports', '/finance/reports/tax', '/personal']

  it('精确匹配优先于前缀', () => {
    expect(matchMenuPath(paths, '/finance/reports')).toBe('/finance/reports')
  })

  it('互为前缀的入口只点亮最长匹配', () => {
    expect(matchMenuPath(paths, '/finance/reports/tax')).toBe('/finance/reports/tax')
  })

  it('子页面保持入口点亮', () => {
    expect(matchMenuPath(paths, '/finance/books')).toBe('/finance/books')
  })

  it('根路径只精确匹配，不吞其它路径', () => {
    expect(matchMenuPath(paths, '/')).toBe('/')
    expect(matchMenuPath(paths, '/personal')).toBe('/personal')
  })

  it('无匹配返回 null', () => {
    expect(matchMenuPath(paths, '/nowhere')).toBeNull()
  })
})
