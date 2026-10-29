/** 报表版本六态文案：后端只给状态键，页面统一翻译，避免把用户声明说成已受理。 */
import { TAX_TYPE_LABELS } from './reportFill'

const TEXTS = {
  exported: { exported: '已导出', not_exported: '未导出' },
  submitted: {
    none: '未记录申报', declared: '用户声明已报送，待外部确认',
    confirmed: '已申报（回执已确认）', failed: '回执显示报送失败', conflict: '回执结果冲突',
  },
  receipt: {
    none: '无回执', confirmed: '成功回执已核对', failed: '失败回执已核对', conflict: '同日回执结果冲突',
  },
  paid: {
    none: '暂无缴款证明', confirmed: '已有缴款证明', failed: '缴款失败凭证',
    documents_only: '仅有缴款资料待核对',
  },
  posted: { posted: '已入账', pending: '待入账', not_applicable: '不适用（无应缴税款）' },
  archived: {
    not_archived: '未归档', archived: '已归档', archived_with_difference: '已归档，核对有差异',
  },
}

const TONES = {
  exported: { exported: 'info', not_exported: 'info' },
  submitted: { confirmed: 'success', declared: 'warning', failed: 'danger', conflict: 'danger', none: 'info' },
  receipt: { confirmed: 'success', failed: 'danger', conflict: 'danger', none: 'info' },
  paid: { confirmed: 'success', failed: 'danger', documents_only: 'warning', none: 'info' },
  posted: { posted: 'success', pending: 'warning', not_applicable: 'info' },
  archived: { archived: 'success', archived_with_difference: 'warning', not_archived: 'info' },
}

const kindLabel = kind => (kind === 'income_tax' ? '企业所得税' : '财务报表')

export function chainItemText(item = {}) {
  return TEXTS[item.key]?.[item.state] || item.state || '未知'
}

export function chainTone(item = {}) {
  return TONES[item.key]?.[item.state] || 'info'
}

export function chainItemDetail(item = {}) {
  const detail = item.detail || {}
  if (item.key === 'exported') {
    return detail.count ? `${detail.count} 个文件：${(detail.files || []).map(file => file.filename).join('、')}` : ''
  }
  if (item.key === 'submitted') {
    return (detail.declarations || []).map(row => `${row.submitted_on} ${kindLabel(row.submission_kind)}`).join('；')
  }
  if (item.key === 'receipt') {
    const receipts = detail.receipts || []
    const latest = receipts[receipts.length - 1]
    return latest ? `${latest.receipt_no} · ${latest.occurred_on}` : ''
  }
  if (item.key === 'paid') {
    if (detail.confirmed_income_tax_paid) return `已核对所得税缴款 ${detail.confirmed_income_tax_paid} 元，不证明全部缴清`
    return (detail.payments || []).map(row => `${row.receipt_no} · ${row.paid_on} · ${row.amount} 元`).join('；')
  }
  if (item.key === 'posted') {
    const numbers = detail.voucher_numbers || []
    if (numbers.length) return `凭证号：${numbers.join('、')}`
    return (detail.due || []).map(
      row => `应缴 ${row.amount} 元（${TAX_TYPE_LABELS[row.tax_type] || '其他税种'}）`).join('；')
  }
  if (item.key === 'archived') {
    const latest = detail.latest
    return latest ? `${latest.archived_on} · ${latest.storage_location}` : ''
  }
  return ''
}

export function summarizeStatusChain(chain = []) {
  return chain.map(item => `${item.label}：${chainItemText(item)}`).join(' · ')
}
