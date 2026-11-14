import api from './index'
export const getBankTransactions = (bankAccountId, params) =>
  api.get('/bank-transactions', { params: { bank_account_id: bankAccountId, ...params } })
export const reverseBankTransaction = (id) => api.post(`/bank-transactions/${id}/reverse`)
export const recognizeBankTransaction = (id, data) => api.post(`/bank-transactions/${id}/recognize`, data)
export default { getBankTransactions, reverseBankTransaction, recognizeBankTransaction }
