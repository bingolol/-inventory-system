import api from './index'

// Suppliers
export const getSuppliers = (params, scope) => api.get('/suppliers', { ...scope,params })
export const createSupplier = (data, scope) => api.post('/suppliers', data, scope)
export const updateSupplier = (id, data, scope) => api.put(`/suppliers/${id}`, data, scope)
export const deleteSupplier = (id, scope) => api.delete(`/suppliers/${id}`, scope)

// Customers
export const getCustomers = (params, scope) => api.get('/customers', { ...scope,params })
export const createCustomer = (data, scope) => api.post('/customers', data, scope)
export const updateCustomer = (id, data, scope) => api.put(`/customers/${id}`, data, scope)
export const deleteCustomer = (id, scope) => api.delete(`/customers/${id}`, scope)

export default {
  getSuppliers, createSupplier, updateSupplier, deleteSupplier,
  getCustomers, createCustomer, updateCustomer, deleteCustomer
}