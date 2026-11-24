import api from './index'
import { businessNameOf, readL1Fields, writeL1Fields } from '../utils/l1Fields'
import { decodeList } from '../composables/readResource'

// ── 后端 L1 分层字段名 ↔ 前端业务字段名 ──
// 改名规则只活在本文件（经 utils/l1Fields.js 的白名单原语）：页面不写 _l1，
// 也不用 ?? 链去兜历史键名。
const SURCHARGE_FIELDS = {
  urban_construction_tax: 'urban_construction_tax_l1',
  education_surcharge: 'education_surcharge_l1',
  local_education_surcharge: 'local_education_surcharge_l1',
}

// 缴款登记：后端 TaxPaymentRegistrationCreate 的字段名与前端业务名对照。
const REGISTRATION_FIELDS = {
  amount: 'amount_l1',
  declared_amount: 'declared_amount_l1',
  tax_office_query_date: 'tax_office_query_date_l1',
  personal_payment_date: 'personal_payment_date_l1',
  payer_name: 'payer_name_l1',
}

// VAT 申报快照：系统建议数、实际申报数、营业收入三个 L1 字段
const VAT_DECLARATION_FIELDS = {
  vat_suggested: 'vat_payable_l1',
  vat_declared: 'declared_vat_l1',
  total_revenue: 'total_revenue_l1',
}

// 增值税报表（季度/月度）与所得税季度估算：销项/进项税额、营业收入
const TAX_REPORT_FIELDS = {
  output_tax: 'output_tax_l1',
  input_tax: 'input_tax_l1',
}
const INCOME_TAX_REPORT_FIELDS = {
  total_revenue: 'total_revenue_l1',
}

// ── 写侧：业务名 → 后端字段名 ──

export function toSurchargePayload(business) {
  return {
    period: business.period,
    ...writeL1Fields(business, SURCHARGE_FIELDS),
    notes: business.notes || '',
    declared_at: business.declared_at || null,
    source_evidence: business.source_evidence || '',
  }
}

export function toRegistrationPayload(business) {
  return {
    tax_type: business.tax_type,
    tax_period: business.tax_period,
    ...writeL1Fields(business, REGISTRATION_FIELDS),
    source_evidence: business.source_evidence || '',
    declared_source_evidence: business.declared_source_evidence || '',
    declared_date: business.declared_date,
  }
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

// ── 读侧：后端行 → 业务字段名 ──

/**
 * 缴款登记行归一。待核字段清单里的后端名也翻成业务名，
 * 否则页面会为了显示中文再写一张 `*_l1 → 中文` 表（那是第二份映射）。
 */
export function fromRegistrationRow(row) {
  if (!row) return null
  return {
    ...row,
    ...readL1Fields(row, REGISTRATION_FIELDS),
    unverified_fields: Array.isArray(row.unverified_fields)
      ? row.unverified_fields.map(name => businessNameOf(name, REGISTRATION_FIELDS))
      : [],
  }
}

export const fromRegistrationRows = rows => decodeList(rows, { label: '缴款登记' }).map(fromRegistrationRow)

/** 附加税明细/汇总行归一（缺值为 null，不折 0） */
export function fromSurchargeDetail(detail) {
  if (!detail) return null
  return readL1Fields(detail, SURCHARGE_FIELDS)
}

/**
 * VAT 申报行归一。`vat_suggested`（系统建议）与 `vat_declared`（实际申报数）
 * 是两个事实，各自保留：缺证是 null，不折成 0（`0` 会被当成「申报了 0 元」）。
 */
export function fromVatDeclarationRow(row) {
  if (!row) return null
  return {
    ...row,
    ...readL1Fields(row, VAT_DECLARATION_FIELDS),
    surcharge_declared: Boolean(row.surcharge_declared),
    surcharge_detail: fromSurchargeDetail({
      urban_construction_tax_l1: row.urban_construction_tax_l1,
      education_surcharge_l1: row.education_surcharge_l1,
      local_education_surcharge_l1: row.local_education_surcharge_l1,
    }),
    surcharge_total: row.surcharge_total === null || row.surcharge_total === undefined
      ? null : Number(row.surcharge_total),
  }
}

export const fromVatDeclarationRows = rows => decodeList(rows, { label: '增值税申报' }).map(fromVatDeclarationRow)

export function fromTaxReport(report) {
  if (!report) return null
  return { ...report, ...readL1Fields(report, TAX_REPORT_FIELDS) }
}

export function fromIncomeTaxReport(report) {
  if (!report) return null
  return { ...report, ...readL1Fields(report, INCOME_TAX_REPORT_FIELDS) }
}

// ── 端点 ──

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
  fromRegistrationRow,
  fromRegistrationRows,
  fromVatDeclarationRow,
  fromVatDeclarationRows,
  fromTaxReport,
  fromIncomeTaxReport,
  toRegistrationPayload,
  toRegistrationChanges,
}
