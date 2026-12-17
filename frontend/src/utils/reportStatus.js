/** 报表版本六态文案：后端只给状态键，页面统一翻译，避免把用户声明说成已受理。 */
import { paymentTaxTypeLabel } from './reportFill'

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
  posted: { posted: '已入账', pending: '待入账', unknown: '待核对（账簿资料不全）', not_applicable: '不适用（无应缴税款）' },
  archived: {
    not_archived: '未归档', archived: '已归档', archived_with_difference: '已归档，核对有差异',
  },
}

const TONES = {
  exported: { exported: 'info', not_exported: 'info' },
  submitted: { confirmed: 'success', declared: 'warning', failed: 'danger', conflict: 'danger', none: 'info' },
  receipt: { confirmed: 'success', failed: 'danger', conflict: 'danger', none: 'info' },
  paid: { confirmed: 'success', failed: 'danger', documents_only: 'warning', none: 'info' },
  posted: { posted: 'success', pending: 'warning', unknown: 'warning', not_applicable: 'info' },
  archived: { archived: 'success', archived_with_difference: 'warning', not_archived: 'info' },
}

const kindLabel = kind => (kind === 'income_tax' ? '企业所得税' : '财务报表')

export function chainItemText(item = {}) {
  return TEXTS[item.key]?.[item.state] || item.state || '未知'
}

export function chainTone(item = {}) {
  return TONES[item.key]?.[item.state] || 'info'
}

export function chainItemDetail(item = {}, enums = null) {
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
      row => `应缴 ${row.amount} 元（${paymentTaxTypeLabel(row.tax_type, enums)}）`).join('；')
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

/** 报表对账状态：三种验证身份各自有话说，计数与状态由后端按身份派生。
 *
 * 身份（后端 reports/reconcile.py 的 EvidenceIdentity）：
 * - independent：两条真不同的路算出来一样，比对结果有证明力；
 * - self_evident：两侧用同一套算法，只能抓展示错，不能证明口径对；
 * - skipped：这一项没验证，必须写明原因。
 *
 * 「对账通过」当且仅当全部字段独立验证且全部匹配（all_verified_matched）；
 * 只有自证不是验证，零验证也不是通过。
 */
const RECONCILE_TEXTS = {
  all_verified_matched: '对账通过（全部独立验证）',
  partial_verified: '部分验证通过（其余未独立验证）',
  mismatch_found: '对账发现差异，需核对',
  self_evident_only: '自证（两侧同源，未独立验证口径）',
  unverified: '未验证，不能当作通过',
}

const RECONCILE_TONES = {
  all_verified_matched: 'success',
  partial_verified: 'info',
  mismatch_found: 'danger',
  self_evident_only: 'warning',
  unverified: 'warning',
}

export function reconcileText(status) {
  return RECONCILE_TEXTS[status] || RECONCILE_TEXTS.unverified
}

export function reconcileTone(status) {
  return RECONCILE_TONES[status] || 'warning'
}

/** 同一报表多列对账结果聚合成一个状态：差异优先，独立验证优先于自证。
 *
 * 输入是后端每列的载荷（含 summary.status 与三个身份计数），这里只做聚合，
 * 不自己重算「验证了几项」——三个计数由后端按字段身份派生。
 */
export function reconcileStatementStatus(results = []) {
  const statuses = results.map(result => result?.summary?.status || 'unverified')
  if (!statuses.length) return 'unverified'
  if (statuses.includes('mismatch_found')) return 'mismatch_found'
  if (statuses.every(status => status === 'all_verified_matched')) return 'all_verified_matched'
  if (statuses.includes('all_verified_matched')) return 'partial_verified'
  if (statuses.every(status => status === 'self_evident_only')) return 'self_evident_only'
  if (statuses.includes('self_evident_only')) return 'partial_verified'
  if (statuses.includes('partial_verified')) return 'partial_verified'
  return 'unverified'
}
