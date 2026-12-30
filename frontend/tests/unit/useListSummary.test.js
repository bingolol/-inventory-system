/**
 * #180 回归：列表合计必须来自后端 summary，不得对"已加载的那一页"求和。
 *
 * 数据刻意构造成"超过一页"：后端 total=21、items 只有第 1 页 3 行，
 * 页面合计若等于本页之和（30/600）即为回归；必须等于后端全量合计。
 */
import { describe, it, expect, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import {fixtureLedger} from './ledgerScopeFixture'
import { useList } from '../../src/composables/useList'
import InvoiceList from '../../src/components/invoices/InvoiceList.vue'

beforeEach(() => {
  // 列表取数按「账本 + 筛选 + 分页」作废旧一代请求，构造资源需要 active pinia
  localStorage.clear();fixtureLedger()
})

const PAGE_ROWS = [
  { total_price: 10, amount_without_tax: 100, tax_amount: 13, amount_with_tax: 113 },
  { total_price: 20, amount_without_tax: 200, tax_amount: 26, amount_with_tax: 226 },
  { total_price: 30, amount_without_tax: 300, tax_amount: 39, amount_with_tax: 339 }
]
// 模拟 21 条数据（超过默认 20 条一页），后端对整个筛选集聚合的结果
const BACKEND_SUMMARY = { total_price: '12345.67', amount_without_tax: '3000.00', tax_amount: '390.00', amount_with_tax: '3390.00' }

describe('useList 合计行（#180）', () => {
  it('合计取后端 summary，而不是本页 items 求和', async () => {
    const api = { getList: async () => ({ items: PAGE_ROWS, total: 21, summary: BACKEND_SUMMARY }) }
    const { loadData, getSummaries } = useList({ api, summaryColumn: 'total_price' })
    await loadData()
    const sums = getSummaries({ columns: [{ property: 'order_no' }, { property: 'total_price' }], data: PAGE_ROWS })
    expect(sums[0]).toBe('合计')
    expect(sums[1]).toBe('¥12,345.67')
    // 旧写法的产物：本页 3 行之和 = ¥60.00，出现即回归
    expect(sums[1]).not.toBe(`¥${(10 + 20 + 30).toLocaleString('zh-CN', { minimumFractionDigits: 2 })}`)
  })

  it('后端没给 summary 时显示占位符，绝不回退成本页之和', async () => {
    const api = { getList: async () => ({ items: PAGE_ROWS, total: 21 }) }
    const { loadData, getSummaries } = useList({ api, summaryColumn: 'total_price' })
    await loadData()
    const sums = getSummaries({ columns: [{ property: 'order_no' }, { property: 'total_price' }], data: PAGE_ROWS })
    expect(sums[1]).toBe('—')
  })

  it('summary 随每次加载刷新（筛选变化后合计跟着变）', async () => {
    let payload = { items: PAGE_ROWS, total: 21, summary: { total_price: '100.00' } }
    const api = { getList: async () => payload }
    const { loadData, getSummaries, summary } = useList({ api, summaryColumn: 'total_price' })
    await loadData()
    expect(getSummaries({ columns: [{ property: 'a' }, { property: 'total_price' }] })[1]).toBe('¥100.00')
    payload = { items: PAGE_ROWS, total: 21, summary: { total_price: '250.00' } }
    await loadData()
    expect(summary.value.total_price).toBe('250.00')
    expect(getSummaries({ columns: [{ property: 'a' }, { property: 'total_price' }] })[1]).toBe('¥250.00')
  })
})

describe('InvoiceList 筛选合计（#180）', () => {
  const stubs = {
    ActionColumn: true,
    'el-table': { template: '<div class="el-table-stub" />', props: ['data'] },
    'el-table-column': { template: '<div />', props: ['prop', 'label'] },
    'el-empty': true,
    'el-tag': { template: '<span><slot /></span>' },
  }

  async function renderList(summary) {
    const wrapper = mount(InvoiceList, {
      props: { invoices: PAGE_ROWS, summary },
      global: { stubs, plugins: [createPinia()], directives: { loading: {} } }
    })
    await flushPromises()
    return wrapper.find('.inv-total').text()
  }

  it('三项合计显示后端全量数字，不是本页 600/78/678 之和', async () => {
    const text = await renderList(BACKEND_SUMMARY)
    expect(text).toContain('筛选合计')
    expect(text).toContain('¥3,000.00')
    expect(text).toContain('¥390.00')
    expect(text).toContain('¥3,390.00')
    // 本页三行相加是 600.00/78.00/678.00，出现即回归
    expect(text).not.toContain('600.00')
    expect(text).not.toContain('678.00')
  })

  it('summary 缺值显示占位符，不回退本页之和', async () => {
    const text = await renderList(null)
    expect(text).toContain('—')
    expect(text).not.toContain('600.00')
  })
})
