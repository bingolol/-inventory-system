import { describe, it, expect } from 'vitest'
import { groupWorkbenchTodos, factTaskCopy } from '../../src/utils/workbenchPresentation'

const row = (key, kind, extra = {}) => ({ key, kind, status: 'pending_confirmation', deadline: { status: 'unverified' }, ...extra })

describe('工作台只翻译明确类型，不从标题猜业务', () => {
  it('完整文件名不进入分组标题，暂缓项保留给独立入口', () => {
    const items = [row('a', 'missing_facts', { title: '供应商_采购_001.pdf' }), row('b', 'missing_facts'), row('c', 'missing_facts', { status: 'deferred' })]
    const groups = groupWorkbenchTodos(items)
    expect(groups).toHaveLength(1)
    expect(groups[0].title).toBe('有 2 份资料还没填完整')
    expect(groups[0].label).toBe('业务资料')
    expect(groups[0].items).toEqual(items.slice(0, 2))
  })
  it('未确认的期限不能制造逾期；已确认逾期与失败不会被合并隐藏', () => {
    const [group] = groupWorkbenchTodos([
      row('a', 'missing_facts', { deadline: { status: 'unverified', overdue: true } }),
      row('b', 'missing_facts', { status: 'execution_failed', deadline: { status: 'confirmed', overdue: true } }),
    ])
    expect(group.overdue).toBe(1)
    expect(group.failed).toBe(1)
    expect(group.items).toHaveLength(2)
  })
  it('未知类型仍可查回原始记录，不推断采购或费用', () => {
    const [group] = groupWorkbenchTodos([row('a', 'new-kind', { title: '采购发票.pdf' })])
    expect(group.title).toBe('有 1 项业务需要处理')
    expect(group.items[0].title).toBe('采购发票.pdf')
    expect(factTaskCopy({ fact_kind: 'new-kind' }).label).toBe('业务记录')
  })
  it('冲突只要求核对，不替用户选择一方', () => {
    const copy = factTaskCopy({ fact_kind: 'usage', value: '待核对', conflict: true })
    expect(copy.title).toContain('不一致')
    expect(copy.description).toContain('两边')
  })
})
