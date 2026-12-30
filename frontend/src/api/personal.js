import api from './index'

// Personal Transactions
export const getPersonalSummary = () => api.get('/personal/summary')
export const getPersonalTransactions = (params, scope) => api.get('/personal', { ...scope,params })
export const getPersonalCategorySummary = (params) => api.get('/personal/category_summary', { params })
export const getPersonalMonthlySummary = (params) => api.get('/personal/monthly_summary', { params })
export const createPersonalTransaction = (data, scope) => api.post('/personal', data, scope)
export const updatePersonalTransaction = (id, data, scope) => api.put(`/personal/${id}`, data, scope)
export const deletePersonalTransaction = (id, scope) => api.delete(`/personal/${id}`, scope)

export default {
  getPersonalSummary, getPersonalTransactions, getPersonalCategorySummary, getPersonalMonthlySummary,
  createPersonalTransaction, updatePersonalTransaction, deletePersonalTransaction
}