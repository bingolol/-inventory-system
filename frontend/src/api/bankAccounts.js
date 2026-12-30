import api from './index'

export const getBankAccounts = scope => api.get('/bank-accounts',scope)
export const createBankAccount = (data, scope) => api.post('/bank-accounts', data, scope)
export const updateBankAccount = (id, data, scope) => api.put(`/bank-accounts/${id}`, data, scope)
export const deleteBankAccount = (id, scope) => api.delete(`/bank-accounts/${id}`, scope)

export default { getBankAccounts, createBankAccount, updateBankAccount, deleteBankAccount }
