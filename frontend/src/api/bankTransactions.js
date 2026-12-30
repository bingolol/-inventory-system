import api from './index'
export const getBankTransactions = (bankAccountId, params,scope) =>
  api.get('/bank-transactions', { ...scope,params: { bank_account_id: bankAccountId, ...params } })
export const reverseBankTransaction = (id) => api.post(`/bank-transactions/${id}/reverse`)
export const recognizeBankTransaction = (id, data) => api.post(`/bank-transactions/${id}/recognize`, data)
// 认领现金流分类：系统不猜归属，没依据的流水进待确认，由用户明确指定进哪一行
export const classifyBankTransaction = (id, data) =>
  api.post(`/bank-transactions/${id}/classify`, data)
export const revokeBankTransactionClassification = (id, reason = '') =>
  api.delete(`/bank-transactions/${id}/classify`, { params: { reason } })
export default {
  getBankTransactions, reverseBankTransaction, recognizeBankTransaction,
  classifyBankTransaction, revokeBankTransactionClassification,
}
