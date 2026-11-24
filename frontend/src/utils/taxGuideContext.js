import api from '../api/index'
import { fromTaxReport } from '../api/invoices'
import { formatDate, formatMoney } from './format'

export const validGuidePeriod = value => typeof value === 'string' && /^\d{4}-(0[1-9]|1[0-2])$/.test(value) && Number(value.slice(0, 4)) >= 1900
export const guideTopics = ['input', 'vat', 'income', 'salary']

export function previousGuideMonth() {
  const date = new Date()
  date.setDate(1)
  date.setMonth(date.getMonth() - 1)
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}`
}

function amount(value) {
  if (value == null || value === '' || !Number.isFinite(Number(value))) throw new Error('报表金额缺失，请先检查数据来源')
  return formatMoney(Number(value))
}

async function readAll(path, params = {}) {
  const result = []
  // 付款接口的 total 当前只是本页条数，因此以短页作为结束信号。
  for (let page = 1; page <= 100; page++) {
    const response = await api.get(path, { params: { ...params, page, page_size: 200 } })
    if (!Array.isArray(response.items)) throw new Error('业务明细未返回，无法检查')
    result.push(...response.items)
    if (response.items.length < 200) return result
  }
  throw new Error('业务记录过多，尚未读取完整；请到明细页核对，不能使用部分合计')
}

function sumMoney(rows, field) {
  const cents = rows.reduce((total, row) => {
    if (row[field] == null || row[field] === '' || !Number.isFinite(Number(row[field]))) throw new Error('业务金额缺失，请先核对原记录')
    return total + Math.round(Number(row[field]) * 100)
  }, 0)
  return amount(cents / 100)
}

export async function loadTaxGuideContext(topic, period) {
  if (!validGuidePeriod(period)) throw new Error('请选择有效月份')
  if (!guideTopics.includes(topic)) throw new Error('请选择有效办税事项')
  const [year, month] = period.split('-').map(Number)
  if (topic === 'income') {
    const start = `${year}-01-01`
    const end = `${period}-${new Date(year, month, 0).getDate()}`
    const report = await api.get('/financial-reports/income-statement', { params: { start_date: start, end_date: end } })
    return {
      scope: `${start} 至 ${end}，本年累计总账利润表`,
      metrics: [
        { label: '账面累计营业收入', value: amount(report.revenue) },
        { label: '账面累计营业成本', value: amount(report.cost_of_goods_sold) },
        { label: '账面累计营业费用', value: amount(report.total_operating_expenses) },
        { label: '账面累计利润总额', value: amount(report.gross_profit_total) },
      ],
      next: '先从累计利润表追查收入、成本和工资费用，再核对以前预缴与实际适用的优惠事项。',
      note: '以上是会计账面累计数，不是已完成纳税调整的应纳税所得额，也不是税务平台申报结果。所属期与申报周期须按税费种认定核对。',
      records: [], recordLabel: '',
    }
  }
  if (topic === 'salary') {
    const [payments, expenses] = await Promise.all([readAll('/payments'), readAll('/expenses', { category: '工资', year })])
    const paid = payments.filter(row => row.payment_type === 'salary' && String(row.payment_date).slice(0, 7) === period)
    const accrued = expenses.filter(row => row.category === '工资' && String(row.expense_date).slice(0, 7) === period)
    return {
      scope: `${period}，工资费用按费用日期、工资付款按付款日期`,
      metrics: [
        { label: '本月工资费用记录', value: sumMoney(accrued, 'amount') },
        { label: '本月工资实付净额', value: sumMoney(paid, 'amount') },
        { label: '付款记录代扣个税净额', value: sumMoney(paid, 'withholding_tax_amount') },
        { label: '工资付款记录（含冲红）', value: `${paid.length} 笔` },
      ],
      next: paid.length ? '先用下列工资付款核对工资表、发放凭据及代扣个税，再进入自然人电子税务局申报。' : '本月没有工资类型付款记录；先核实是否尚未录入、实际没有发放，或登记在其他付款类型中。',
      note: '费用日期与付款日期可能不同，二者不能直接判定差错。这些记录不能代替员工工资表；个税所属期、人员与扣除资料仍需核实。',
      records: paid.slice(0, 5).map(row => ({ id: row.id, title: `${formatDate(row.payment_date)} · 付款编号 ${row.id}`, detail: `实付 ${amount(row.amount)} · 代扣 ${amount(row.withholding_tax_amount)}` })),
      recordLabel: '工资付款记录（最多显示5笔，含冲红）',
    }
  }
  const report = fromTaxReport(await api.get('/tax-report/monthly', { params: { year, month } }))
  if (!Array.isArray(report.invoice_list)) throw new Error('发票明细未返回，无法检查')
  const incoming = report.invoice_list.filter(row => row.direction === 'in')
  const pending = incoming.filter(row => row.certification_status === 'pending')
  return {
    scope: `${period}，按开票月份读取系统税务报表`,
    metrics: [
      { label: '销项发票不含税金额', value: amount(report.output_total) },
      { label: '销项发票税额', value: amount(report.output_tax) },
      { label: '系统报表进项税额', value: amount(report.input_tax) },
      { label: '本月开票待登记认证', value: `${pending.length} 张` },
    ],
    next: pending.length ? `先核对 ${pending.length} 张尚未登记认证的当月进项发票，再与平台用途确认结果比对。` : '当月发票中未发现待登记认证记录；下一步核对平台所属期、跨期发票和实际用途。',
    note: '此处按开票月份汇总，不等于实际抵扣所属期；不包含未开票收入，也不能证明税务平台已经确认或申报。',
    records: pending.slice(0, 5).map(row => ({ id: row.id, title: row.invoice_no || `发票编号 ${row.id}`, detail: `${row.counterparty_name || '请核对交易对方'} · 税额 ${amount(row.tax_amount)}` })),
    recordLabel: '待核对进项发票（最多显示5张）',
  }
}
