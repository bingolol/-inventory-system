import api from './index'
// Purchases
export const getPurchases = (params) => api.get('/purchases', { params })
export const createPurchase = (data) => api.post('/purchases', data)
export const updatePurchase = (id, data) => api.put(`/purchases/${id}`, data)
export const deletePurchase = (id) => api.delete(`/purchases/${id}`)
// Sales
export const getSales = (params) => api.get('/sales', { params })
export const createSale = (data) => api.post('/sales', data)
export const updateSale = (id, data) => api.put(`/sales/${id}`, data)
export const deleteSale = (id) => api.delete(`/sales/${id}`)
// 无票通道（有票仍走发票驱动 /api/invoices/quick；POST /api/purchases 与 /api/sales 已停用）
export const createNoInvoicePurchase = (data) => api.post('/purchases/no-invoice', data)
export const createNoInvoiceSale = (data) => api.post('/sales/no-invoice', data)
export default {
  getPurchases, createPurchase, updatePurchase, deletePurchase,
  getSales, createSale, updateSale, deleteSale,
  createNoInvoicePurchase, createNoInvoiceSale,
}
