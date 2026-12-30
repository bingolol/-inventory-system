import api from './index'
export const getReceipts = (params, scope) => api.get('/receipts', { ...scope,params })
export const getReceipt = (id) => api.get('/receipts/' + id)
export const createReceipt = (data, scope) => api.post('/receipts', data, scope)
export const reverseReceipt = (id, scope) => api.post(`/receipts/${id}/reverse`, null, scope)
export default {
  getReceipts, getReceipt, createReceipt, reverseReceipt,
}