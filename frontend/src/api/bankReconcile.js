import api from './index'

const query = (period, bankAccountId, statementId) => ({
  period,
  ...(bankAccountId != null ? {bank_account_id: bankAccountId} : {}),
  ...(statementId != null ? {statement_id: statementId} : {}),
})

export const importBankStatement = (data, scope) => api.post('/bank/statement', data, scope)
export const getBankStatement = (id, scope) => api.get('/bank/statement/' + id, scope)
export const reconcileBank = (period, bankAccountId, statementId, scope) =>
  api.post('/bank/reconcile', null, {...scope, params: query(period, bankAccountId, statementId)})
export const getReconciliation = (period, bankAccountId, statementId, scope) =>
  api.get('/bank/reconciliation', {...scope, params: query(period, bankAccountId, statementId)})
export const confirmReconciliation = (id, scope) => api.post(`/bank/reconciliation/${id}/confirm`, null, scope)
export const generateReconciliationEntry = (id, scope) => api.post(`/bank/reconciliation/${id}/generate-entry`, null, scope)
export const reviseReconciliation = (id, reason, scope) => api.post(`/bank/reconciliation/${id}/revise`, {reason}, scope)
export const confirmReconciliationFee = (id, itemId, data, scope) => api.post(`/bank/reconciliation/${id}/items/${itemId}/confirm-fee`, data, scope)
export const createBankEntry = (data, scope) => api.post('/bank/entry', data, scope)
export default {
  importBankStatement, getBankStatement, reconcileBank, getReconciliation,
  confirmReconciliation, generateReconciliationEntry, createBankEntry, reviseReconciliation, confirmReconciliationFee,
}
