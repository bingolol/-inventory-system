import api from './index'

export const getPendingDeclarations = () => api.get('/tax/pending-declarations')
export const getDeclarations = () => api.get('/tax/declarations')
// VAT 申报/订正（force=true 覆盖重建，用于补录实际申报数；#133）
export const declareVAT = (period, data, force = false) => api.post('/tax/declare', {
  period,
  // 实际申报应缴数（可空=缺证，缴款按系统建议值）+ 申报日期 + 证据来源
  declared_vat_l1: data.declared_vat_l1 ?? null,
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
export const createPaymentRegistration = data => api.post('/tax/payment-registrations', data)
export const correctPaymentRegistration = (id, changes) => api.patch(`/tax/payment-registrations/${id}`, changes)
export const declareSurcharge = (period, data) => api.post('/tax/surcharge-declaration', {
  period,
  urban_construction_tax_l1: data.urban_construction_tax_l1,
  education_surcharge_l1: data.education_surcharge_l1,
  local_education_surcharge_l1: data.local_education_surcharge_l1,
  notes: data.notes || '',
  // 实际申报日期（可空=缺证，后端留空并标待核）与证据来源（#132）
  declared_at: data.declared_at || null,
  source_evidence: data.source_evidence || '',
})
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
}
