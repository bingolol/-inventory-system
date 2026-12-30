import api from './index'
// Products
export const getProducts = (params,scope) => api.get('/products', { ...scope,params })
export const createProduct = (data,scope) => api.post('/products', data,scope)
export const updateProduct = (id, data,scope) => api.put(`/products/${id}`, data,scope)
export const deleteProduct = (id,scope) => api.delete(`/products/${id}`,scope)
export const getCategories = (scope) => api.get('/products/categories/list',scope)
// Inventory
export const getInventory = (params,scope) => api.get('/inventory', { ...scope,params })
export const getAlerts = () => api.get('/inventory/alerts')
export const adjustInventory = (productId, data,scope) => api.put(`/inventory/${productId}`, data,scope)
export const readAdjustment=(productId,adjustmentId,scope)=>api.get(`/inventory/${productId}/adjustments/${adjustmentId}`,scope)
export const approveAdjustment=(productId,data,scope)=>api.post(`/inventory/${productId}/approve`,data,scope)
export const reverseAdjustment=(productId,adjustmentId,reason,scope)=>api.post(`/inventory/${productId}/adjustments/${adjustmentId}/reverse`,{reason},scope)
export default {
  getProducts, createProduct, updateProduct, deleteProduct, getCategories,
  getInventory, getAlerts, adjustInventory,readAdjustment,approveAdjustment,reverseAdjustment,
}