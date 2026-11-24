// 税款缴款登记与差异展示的文案/格式化（#289）。
// 缺证一律显示「未知」，不当作 0；登记行双日期并存，各自保留。
// 税种值集与中文标签不在本文件维护：唯一出处是 /api/enums 的 payment_tax_type 域
// （真相源 backend/enums.py 的 PaymentTaxType），页面与组件都从 enums store 取。
import { formatMoney } from './format'

export const REGISTRATION_FIELD_LABELS = {
  declared_amount: '申报口径金额',
  tax_office_query_date: '税务查询日期',
  personal_payment_date: '个人付款日期',
  payer_name: '实际付款人',
  source_evidence: '实缴来源证据',
  declared_source_evidence: '申报来源证据',
  declared_date: '申报日期',
}

export const registrationFieldLabel = field => REGISTRATION_FIELD_LABELS[field] || field

export const registrationStatusLabel = status => (status === 'converted' ? '已转付款' : '已登记')

// 日期关系独立于字段级待核：双日期填齐但不同且未确认时，仍要明确提示
export const DATE_RELATION_STATUS_LABELS = {
  pending: '日期关系待核',
  confirmed: '日期关系已确认',
}

export const dateRelationStatusLabel = status => DATE_RELATION_STATUS_LABELS[status] || ''

export const displayOrUnknown = value => (value === null || value === undefined ? '未知' : formatMoney(value))

export const declaredSourceText = source => {
  if (!source) return '缺申报快照（未知，不当作 0）'
  const date = source.declared_date ? `，申报日 ${source.declared_date}` : '，申报日期待核'
  return `快照#${source.snapshot_id}（${source.basis}${date}）`
}

export const paidSourceText = entries => {
  if (!entries?.length) return '无正式缴款记录'
  return entries
    .map(entry => `缴款#${entry.payment_id} ${formatMoney(entry.amount)}（${entry.payment_date || '日期待核'}）`)
    .join('；')
}

export const registeredSourceText = entries => {
  if (!entries?.length) return '无登记行'
  return entries
    .map(entry => {
      const dates = []
      if (entry.tax_office_query_date) dates.push(`税务查询 ${entry.tax_office_query_date}`)
      if (entry.personal_payment_date) dates.push(`个人付款 ${entry.personal_payment_date}`)
      const pending = entry.verification_status === 'pending' ? '（待核）' : ''
      const relationPending = entry.date_relation_status === 'pending' ? '（日期关系待核）' : ''
      return `登记#${entry.registration_id} ${formatMoney(entry.amount)}${dates.length ? `（${dates.join('、')}）` : ''}${pending}${relationPending}`
    })
    .join('；')
}
