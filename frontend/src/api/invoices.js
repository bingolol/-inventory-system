import api from './index'
// Invoices
export const getInvoices = (params) => api.get('/invoices', { params })
export const getInvoice = (id) => api.get(`/invoices/${id}`)
export const createInvoice = (data) => api.post('/invoices', data)
export const updateInvoice = (id, data) => api.put(`/invoices/${id}`, data)
// GT-D03：认证日期由用户录入（与平台用途确认日期一致），不能省略
export const certifyInvoice = (id, certificationDate) =>
  api.post(`/invoices/${id}/certify`, { certification_date: certificationDate })
export const reverseInvoice = (id, reason) => api.post(`/invoices/${id}/reverse`, null, { params: { reason } })
export const quickCreateInvoice = (data) => api.post('/invoices/quick', data)
// 金额推导预填：计算权在后端唯一真相源 utils/price.py，前端不自带公式
export const deriveAmounts = (lines) => api.post('/invoices/derive-amounts', { lines })
// Tax Report
export const getTaxReport = (year, quarter) => api.get('/tax-report', { params: { year, quarter } })
export const getIncomeTaxReport = (year, quarter) => api.get('/income-tax-report', { params: { year, quarter } })
export const getTaxReportMonthly = (year, month) => api.get('/tax-report/monthly', { params: { year, month } })
export const taxCheck = (params) => api.get('/tax/check', { params })
export default {
  getInvoices, getInvoice, createInvoice, updateInvoice, certifyInvoice, reverseInvoice,
  quickCreateInvoice, deriveAmounts,
  getTaxReport, getIncomeTaxReport, getTaxReportMonthly, taxCheck,
}