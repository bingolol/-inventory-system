import api from './index'

// ── 后端 L1 分层字段名 ↔ 前端业务字段名 ──
// 后端字段名带 _l1 后缀（L1 = 外部输入层，见 CONTEXT.md 数据层级），前端只说业务概念。
// 改名规则只活在这里：页面不写 _l1，也不用 ?? 链去兜历史键名。
// 按白名单逐字段声明，不做「有 _l1 就自动剥」的推断——推断会把后端新增字段静默带进前端。
const SURCHARGE_FIELDS = {
  urban_construction_tax: 'urban_construction_tax_l1',
  education_surcharge: 'education_surcharge_l1',
  local_education_surcharge: 'local_education_surcharge_l1',
}

export function toSurchargePayload(business) {
  const payload = { period: business.period }
  for (const [businessKey, backendKey] of Object.entries(SURCHARGE_FIELDS)) {
    payload[backendKey] = business[businessKey]
  }
  payload.notes = business.notes || ''
  payload.declared_at = business.declared_at || null
  payload.source_evidence = business.source_evidence || ''
  return payload
}

// 缴款登记：后端 TaxPaymentRegistrationCreate 的字段名与前端业务名对照。
// 与附加税同理，映射只活在这里；页面与表单只说业务名。
const REGISTRATION_FIELDS = {
  amount: 'amount_l1',
  declared_amount: 'declared_amount_l1',
  tax_office_query_date: 'tax_office_query_date_l1',
  personal_payment_date: 'personal_payment_date_l1',
  payer_name: 'payer_name_l1',
}

export function toRegistrationPayload(business) {
  const payload = { tax_type: business.tax_type, tax_period: business.tax_period }
  for (const [businessKey, backendKey] of Object.entries(REGISTRATION_FIELDS)) {
    payload[backendKey] = business[businessKey]
  }
  payload.source_evidence = business.source_evidence || ''
  payload.declared_source_evidence = business.declared_source_evidence || ''
  payload.declared_date = business.declared_date
  return payload
}

// 订正只传有值字段（后端拒绝显式 null 清空）：空字段在这里过滤，
// 页面不必再记「哪些字段能发」。
export function toRegistrationChanges(business) {
  const changes = {}
  for (const [businessKey, backendKey] of Object.entries(REGISTRATION_FIELDS)) {
    const value = business[businessKey]
    if (value !== null && value !== undefined && value !== '') changes[backendKey] = value
  }
  for (const key of ['source_evidence', 'declared_source_evidence', 'date_relation_note']) {
    const value = business[key]
    if (value !== null && value !== undefined && value !== '') changes[key] = value
  }
  if (business.declared_date !== null && business.declared_date !== undefined && business.declared_date !== '') {
    changes.declared_date = business.declared_date
  }
  return changes
}

// 读侧：后端返回值可能是明细行（带 _l1）或汇总行（带 surcharge_ 前缀），
// 两种形态都归一成业务字段名，页面不再做 ?? 链。
export function fromSurchargeDetail(detail) {
  if (!detail) return null
  const out = {}
  for (const [businessKey, backendKey] of Object.entries(SURCHARGE_FIELDS)) {
    const value = detail[backendKey] ?? detail[businessKey] ?? detail['surcharge_' + businessKey]
    out[businessKey] = value == null ? null : +value
  }
  return out
}

export const getPendingDeclarations = () => api.get('/tax/pending-declarations')
export const getDeclarations = () => api.get('/tax/declarations')
// VAT 申报/订正（force=true 覆盖重建，用于补录实际申报数；#133）
export const declareVAT = (period, data, force = false) => api.post('/tax/declare', {
  period,
  // 实际申报应缴数（可空=缺证，缴款按系统建议值）+ 申报日期 + 证据来源
  declared_vat_l1: data.vat_declared ?? null,
  declared_at: data.declared_at || null,
  source_evidence: data.source_evidence || '',
}, { params: { force } })
export const getIncomeTaxDeclarations = () => api.get('/tax/income-tax-declarations')
export const getDeclarationStatus = (period, taxType) => api.get('/tax/declaration-status', {
  params: taxType ? { period, tax_type: taxType } : { period },
})
// 缴款登记（事实层，登记≠过账）与三口径差异汇总（只展示不调平，#289）
export const getPaymentRegistrations = params => api.get('/tax/payment-registrations', { params })
export const getPaymentDifferences = () => api.get('/tax/payment-differences')
export const createPaymentRegistration = data =>
  api.post('/tax/payment-registrations', toRegistrationPayload(data))
export const correctPaymentRegistration = (id, changes) =>
  api.patch(`/tax/payment-registrations/${id}`, toRegistrationChanges(changes))
export const declareSurcharge = (period, data) =>
  api.post('/tax/surcharge-declaration', toSurchargePayload({ ...data, period }))
export const declareIncomeTax = (period, data) => api.post('/tax/income-tax-declaration', {
  period,
  declared_prepaid_cumulative: data.declared_prepaid_cumulative,
  tax_supplement: data.tax_supplement,
  actual_tax_payable: data.actual_tax_payable,
  reduction_amount: data.reduction_amount,
  special_business_prepaid: data.special_business_prepaid || 0,
  form_version: data.form_version || '',
  source_evidence: data.source_evidence || '',
  notes: data.notes || '',
})
export default {
  getPendingDeclarations,
  getDeclarations,
  getIncomeTaxDeclarations,
  getDeclarationStatus,
  getPaymentRegistrations,
  getPaymentDifferences,
  createPaymentRegistration,
  correctPaymentRegistration,
  declareSurcharge,
  declareIncomeTax,
  toSurchargePayload,
  fromSurchargeDetail,
  toRegistrationPayload,
  toRegistrationChanges,
}
