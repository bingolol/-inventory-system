import api from './index'
export const getPayments = (params, scope) => api.get('/payments', { ...scope,params })
export const getPayment = (id, scope) => api.get('/payments/' + id, scope)
export const createPayment = (data, scope) => api.post('/payments', data, scope)
export const reversePayment = (id, scope) => api.post(`/payments/${id}/reverse`, null, scope)
export default {
  getPayments, getPayment, createPayment, reversePayment,
}