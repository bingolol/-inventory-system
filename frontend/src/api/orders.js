import api from './index'
// Purchases
export const getPurchase = (id,scope) => api.get(`/purchases/${id}`,scope)
export const getPurchases = (params, scope) => api.get('/purchases', { ...scope,params })
export const createPurchase = (data, scope) => api.post('/purchases', data, scope)
export const updatePurchase = (id, data, scope) => api.put(`/purchases/${id}`, data, scope)
export const deletePurchase = (id, scope) => api.delete(`/purchases/${id}`, scope)
export const cancelPurchase = (id, params,scope) => api.post(`/purchases/${id}/cancel`, null, { ...scope,params })
// Sales
export const getSale = (id,scope) => api.get(`/sales/${id}`,scope)
export const getSales = (params, scope) => api.get('/sales', { ...scope,params })
export const createSale = (data, scope) => api.post('/sales', data, scope)
export const getSaleForEdit = (id, scope) => api.get(`/sales/${id}/edit`, scope)
export const updateSale = (id, data, scope) => api.put(`/sales/${id}`, data, scope)
export const deleteSale = (id, scope) => api.delete(`/sales/${id}`, scope)
export const cancelSale = (id, params,scope) => api.post(`/sales/${id}/cancel`, null, { ...scope,params })
// 无票通道（有票仍走发票驱动 /api/invoices/quick；POST /api/purchases 与 /api/sales 已停用）
export const createNoInvoicePurchase = (data, binding) => api.post('/purchases/no-invoice', data, binding)
export const createNoInvoiceSale = (data, binding) => api.post('/sales/no-invoice', data, binding)
const noInvoiceAttemptPath = orderType => orderType === 'sale'
  ? '/sales/no-invoice/attempt' : '/purchases/no-invoice/attempt'
export const fetchNoInvoiceAttempt = (orderType, binding) => api.get(noInvoiceAttemptPath(orderType), binding)
export const reserveNoInvoiceAttempt = (orderType, draft, binding) => api.post(noInvoiceAttemptPath(orderType), draft, binding)
export const executeNoInvoiceAttempt = (orderType, attemptId, binding,review) =>
  api.post(`${noInvoiceAttemptPath(orderType)}/${attemptId}/execute`, null, review?{...binding,params:review}:binding)
export const resolveNoInvoiceAttempt = (orderType, attemptId, disposition, binding,review) =>
  api.delete(`${noInvoiceAttemptPath(orderType)}/${attemptId}`, { ...binding, params: { disposition,...review } })
// 未来属期挂起的单据：业务日期到达后手动确认转正；状态机拒绝重复确认（只生效一次）
export const confirmSuspendedPurchase = (id, scope) => api.post(`/purchases/${id}/confirm-suspension`, null, scope)
export const confirmSuspendedSale = (id, scope) => api.post(`/sales/${id}/confirm-suspension`, null, scope)
export default {
  getPurchases,getPurchase, createPurchase, updatePurchase, deletePurchase, cancelPurchase,
  getSales, getSale, getSaleForEdit, createSale, updateSale, deleteSale, cancelSale,
  createNoInvoicePurchase, createNoInvoiceSale,
  fetchNoInvoiceAttempt, reserveNoInvoiceAttempt, executeNoInvoiceAttempt, resolveNoInvoiceAttempt,
  confirmSuspendedPurchase, confirmSuspendedSale,
}
