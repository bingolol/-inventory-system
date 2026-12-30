import api from './index'

export const getAccounts = () => api.get('/accounts')
export const getTaxpayerIdentities = (accountId,scope) => api.get(`/accounts/${accountId}/taxpayer-identities`,scope)
export const updateAccount = (id, data, ledgerUid, scope) => api.put(`/accounts/${id}`, data, { ...scope, _boundLedgerUid: ledgerUid })
export const createAccount = (data,scope) => api.post('/accounts', data,scope)
export const deleteAccount = (id, ledgerUid,scope,data) => api.delete(`/accounts/${id}`, { ...scope,_boundLedgerUid:ledgerUid,data })
export const changeLifecycle = (id,data,scope) => api.post(`/accounts/${id}/lifecycle`,data,scope)

export const confirmTaxpayerIdentity = (id,recordId,data,scope) => api.post(`/accounts/${id}/taxpayer-identities/${recordId}/confirm`,data,scope)
export const correctTaxpayerIdentity = (id,recordId,data,scope) => api.post(`/accounts/${id}/taxpayer-identities/${recordId}/correction`,data,scope)

export default { getAccounts, getTaxpayerIdentities, updateAccount, createAccount, deleteAccount, changeLifecycle, confirmTaxpayerIdentity, correctTaxpayerIdentity }
