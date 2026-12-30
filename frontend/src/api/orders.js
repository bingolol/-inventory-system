import api from './index'
// Purchases
export const getPurchases = (params) => api.get('/purchases', { params })
export const createPurchase = (data) => api.post('/purchases', data)
export const updatePurchase = (id, data) => api.put(`/purchases/${id}`, data)
export const deletePurchase = (id) => api.delete(`/purchases/${id}`)
export const cancelPurchase = (id, params) => api.post(`/purchases/${id}/cancel`, null, { params })
// Sales
export const getSales = (params) => api.get('/sales', { params })
export const createSale = (data) => api.post('/sales', data)
export const getSaleForEdit = (id) => api.get(`/sales/${id}/edit`)
export const updateSale = (id, data) => api.put(`/sales/${id}`, data)
export const deleteSale = (id) => api.delete(`/sales/${id}`)
export const cancelSale = (id, params) => api.post(`/sales/${id}/cancel`, null, { params })
// 无票通道（有票仍走发票驱动 /api/invoices/quick；POST /api/purchases 与 /api/sales 已停用）
export const createNoInvoicePurchase = (data, binding) => api.post('/purchases/no-invoice', data, binding)
export const createNoInvoiceSale = (data, binding) => api.post('/sales/no-invoice', data, binding)
const noInvoiceAttemptPath = orderType => orderType === 'sale'
  ? '/sales/no-invoice/attempt' : '/purchases/no-invoice/attempt'
export const fetchNoInvoiceAttempt = (orderType, binding) => api.get(noInvoiceAttemptPath(orderType), binding)
export const reserveNoInvoiceAttempt = (orderType, draft, binding) => api.post(noInvoiceAttemptPath(orderType), draft, binding)
export const executeNoInvoiceAttempt = (orderType, attemptId, binding) =>
  api.post(`${noInvoiceAttemptPath(orderType)}/${attemptId}/execute`, null, binding)
export const resolveNoInvoiceAttempt = (orderType, attemptId, disposition, binding) =>
  api.delete(`${noInvoiceAttemptPath(orderType)}/${attemptId}`, { ...binding, params: { disposition } })
// 未来属期挂起的单据：业务日期到达后手动确认转正；状态机拒绝重复确认（只生效一次）
export const confirmSuspendedPurchase = (id) => api.post(`/purchases/${id}/confirm-suspension`)
export const confirmSuspendedSale = (id) => api.post(`/sales/${id}/confirm-suspension`)
export default {
  getPurchases, createPurchase, updatePurchase, deletePurchase, cancelPurchase,
  getSales, getSaleForEdit, createSale, updateSale, deleteSale, cancelSale,
  createNoInvoicePurchase, createNoInvoiceSale,
  fetchNoInvoiceAttempt, reserveNoInvoiceAttempt, executeNoInvoiceAttempt, resolveNoInvoiceAttempt,
  confirmSuspendedPurchase, confirmSuspendedSale,
}
