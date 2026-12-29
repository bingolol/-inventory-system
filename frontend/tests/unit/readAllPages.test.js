import { describe, expect, it, vi } from 'vitest'
import { readAllPages } from '../../src/composables/readAllPages'

describe('完整关联资料分页', () => {
  it.each([0, 19, 20, 21, 100, 201])('读取 %s 条，保留筛选且不把同一页重复当作全量', async (total) => {
    const items = Array.from({ length: total }, (_, i) => ({ id: i + 1 }))
    const getPage = vi.fn(async ({ page, page_size }) => ({
      items: items.slice((page - 1) * page_size, page * page_size), total,
    }))
    expect(await readAllPages(getPage, { customer_id: 12 })).toEqual(items)
    expect(getPage.mock.calls.map(([p]) => p)).toEqual(
      Array.from({ length: Math.max(1, Math.ceil(total / 100)) }, (_, i) => ({
        page: i + 1, page_size: 100, customer_id: 12,
      })),
    )
  })
  it('页号被忽略、返回相同资料时不交付误导性的列表', async () => {
    const items = Array.from({ length: 100 }, (_, i) => ({ id: i + 1 }))
    const getPage = vi.fn(async () => ({ items, total: 200 }))
    await expect(readAllPages(getPage)).rejects.toThrow('重复')
    expect(getPage).toHaveBeenCalledTimes(2)
  })
  it('客户或账本已切换时不读取下一页，不提交过期结果', async () => {
    let current = true
    const getPage = vi.fn(async () => {
      current = false
      return { items: [], total: 201 }
    })
    expect(await readAllPages(getPage, { customer_id: 12 }, () => current)).toBeNull()
    expect(getPage).toHaveBeenCalledTimes(1)
  })
})
