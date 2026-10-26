import api from './index'

export const getPendingDeclarations = () => api.get('/tax/pending-declarations')
export const getDeclarations = () => api.get('/tax/declarations')
export const getIncomeTaxDeclarations = () => api.get('/tax/income-tax-declarations')
export const getDeclarationStatus = (period, taxType) => api.get('/tax/declaration-status', {
  params: taxType ? { period, tax_type: taxType } : { period },
})
export const declareSurcharge = (period, data) => api.post('/tax/surcharge-declaration', {
  period,
  urban_construction_tax_l1: data.urban_construction_tax_l1,
  education_surcharge_l1: data.education_surcharge_l1,
  local_education_surcharge_l1: data.local_education_surcharge_l1,
  notes: data.notes || '',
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
  declareSurcharge,
  declareIncomeTax,
}
