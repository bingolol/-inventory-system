import api from './index'

export const getAccounts = () => api.get('/accounts')
export const getTaxpayerIdentities = (accountId) => api.get(`/accounts/${accountId}/taxpayer-identities`)
export const updateAccount = (id, data) => api.put(`/accounts/${id}`, data)
export const createAccount = (data) => api.post('/accounts', data)
export const deleteAccount = (id) => api.delete(`/accounts/${id}`)

export default { getAccounts, getTaxpayerIdentities, updateAccount, createAccount, deleteAccount }
