import api from './index'

export const getAccounts = () => api.get('/accounts')
export const getTaxpayerIdentities = (accountId) => api.get(`/accounts/${accountId}/taxpayer-identities`)
export const updateAccount = (id, data, ledgerUid) => api.put(`/accounts/${id}`, data, { _boundLedgerUid: ledgerUid })
export const createAccount = (data) => api.post('/accounts', data)
export const deleteAccount = (id, ledgerUid) => api.delete(`/accounts/${id}`, { _boundLedgerUid: ledgerUid })

export default { getAccounts, getTaxpayerIdentities, updateAccount, createAccount, deleteAccount }
