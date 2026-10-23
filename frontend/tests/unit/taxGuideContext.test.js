import { describe, it, expect, vi, beforeEach } from 'vitest'
import api from '../../src/api/index'
import { loadTaxGuideContext } from '../../src/utils/taxGuideContext'

vi.mock('../../src/api/index', () => ({ default: { get: vi.fn() } }))
beforeEach(() => vi.clearAllMocks())

describe('办税引导与账本数据衔接', () => {
  it('按选定月份读取已有报表，指出尚未登记认证的当月进项', async () => {
    api.get.mockResolvedValue({ output_total: '100', output_tax_l1: '13', input_tax_l1: '6.5', invoice_list: [
      { id: 1, direction: 'in', certification_status: 'pending', invoice_no: '待核对发票', tax_amount: '6.5' },
    ] })
    const context = await loadTaxGuideContext('input', '2026-09')
    expect(api.get).toHaveBeenCalledWith('/tax-report/monthly', { params: { year: 2026, month: 9 } })
    expect(context.next).toContain('1 张')
    expect(context.records[0].title).toContain('待核对发票')
    expect(context.note).toContain('开票月份')
  })

  it('所得税准备数据读取年初至所选月末的总账利润表，不拿单季税额代替累计数据', async () => {
    api.get.mockResolvedValue({ revenue: '1000', cost_of_goods_sold: '500', total_operating_expenses: '200', gross_profit_total: '300' })
    const context = await loadTaxGuideContext('income', '2026-09')
    expect(api.get).toHaveBeenCalledWith('/financial-reports/income-statement', { params: { start_date: '2026-01-01', end_date: '2026-09-30' } })
    expect(context.scope).toContain('2026-01-01')
    expect(context.metrics.find(row => row.label === '账面累计利润总额').value).toContain('300.00')
    expect(context.note).toContain('纳税调整')
  })

  it('工资付款翻页读取，不把第一页条数当作全部记录；保留冲红的负数影响', async () => {
    api.get.mockImplementation((url, { params }) => {
      if (url === '/expenses') return Promise.resolve({ items: [{ id: 9, amount: '100', expense_date: '2026-09-01', category: '工资' }] })
      if (params.page === 1) return Promise.resolve({ total: 200, items: Array.from({ length: 200 }, (_, id) => ({ id, payment_type: 'purchase', payment_date: '2026-09-01', amount: '1' })) })
      return Promise.resolve({ total: 2, items: [
        { id: 201, payment_type: 'salary', payment_date: '2026-09-10', amount: '90', withholding_tax_amount: '10' },
        { id: 202, payment_type: 'salary', payment_date: '2026-09-11', amount: '-20', withholding_tax_amount: '-2' },
      ] })
    })
    const context = await loadTaxGuideContext('salary', '2026-09')
    expect(context.metrics.find(row => row.label === '本月工资实付净额').value).toContain('70.00')
    expect(context.metrics.find(row => row.label === '付款记录代扣个税净额').value).toContain('8.00')
    expect(context.metrics.find(row => row.label === '本月工资费用记录').value).toContain('100.00')
    expect(context.note).toContain('不能代替员工工资表')
    expect(api.get).toHaveBeenCalledWith('/payments', { params: { page: 2, page_size: 200 } })
  })

  it('接口失败或者缺少金额时不显示为零', async () => {
    api.get.mockRejectedValueOnce(new Error('读取失败'))
    await expect(loadTaxGuideContext('vat', '2026-09')).rejects.toThrow('读取失败')
    api.get.mockResolvedValueOnce({ invoice_list: [] })
    await expect(loadTaxGuideContext('vat', '2026-09')).rejects.toThrow('金额缺失')
  })
})
