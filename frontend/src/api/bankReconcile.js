import api from './index'
export const importBankStatement = (data) => api.post('/bank/statement', data)
export const reconcileBank = (period) => api.post('/bank/reconcile', null, { params: { period } })
export const getReconciliation = (period) => api.get('/bank/reconciliation', { params: { period } })
export const confirmReconciliation = (id) => api.post(`/bank/reconciliation/${id}/confirm`)
export const generateReconciliationEntry = (id) => api.post(`/bank/reconciliation/${id}/generate-entry`)
export const createBankEntry = (data) => api.post('/bank/entry', data)
export default {
  importBankStatement, reconcileBank, getReconciliation,
  confirmReconciliation, generateReconciliationEntry, createBankEntry,
}