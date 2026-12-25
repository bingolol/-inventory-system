import api from './index'
// Reports (业务报表)
export const getOverview = () => api.get('/reports/overview')
export const getTrend = (params) => api.get('/reports/trend', { params })
// Financial Reports (财务报表)
export const getBalanceSheet = (date, { trace } = {}) => api.get('/financial-reports/balance-sheet', { params: { date, ...(trace ? { trace: true } : {}) } })
export const getIncomeStatement = (startDate, endDate, { trace } = {}) => api.get('/financial-reports/income-statement', { params: { start_date: startDate, end_date: endDate, ...(trace ? { trace: true } : {}) } })
export const getFinancialSummary = (date) => api.get('/financial-reports/financial-summary', { params: { date } })
export const getCWBBXQYKJZZ = (reportType, date, { reconcile } = {}) => api.get('/financial-reports/cwbb-xqykjzz', { params: { report_type: reportType, date, ...(reconcile ? { reconcile: true } : {}) } })
// Cash Flows
// 核对结果（只读）：报表页、月结预览与助手共用同一份（四行分项）
export const getReconciliationSummary = (date) => api.get('/accounting/reconciliation-summary', { params: date ? { date } : {} })
export const getCashFlowStatement = (startDate, endDate) => api.get('/cash-flows/statement', { params: { start_date: startDate, end_date: endDate } })
export const getCashFlowTransactions = (params) => api.get('/cash-flows/transactions', { params })
export const createCashFlowTransaction = (data) => api.post('/cash-flows/transactions', data)
export const reverseCashFlowTransaction = (id) => api.post(`/cash-flows/transactions/${id}/reverse`)
// Month Close
// require_confirm 由前端显式给出：默认 true，存在未结转项目成本时后端先返回 409
// MONTH_END_CONFIRM_REQUIRED；只有用户针对该项确认后才传 false。不吃后端默认值
//（后端默认 false 是给直连调用保留的旧语义）。
export const monthClose = (period, { requireConfirm = true } = {}) =>
  api.post('/finance/month-close', { period, require_confirm: requireConfirm })
// 月结预检（只读）：阻断项/已月结状态/银行对账状态/待核事项，执行前先读它
export const monthClosePreview = (period) => api.get('/finance/month-close/preview', { params: { period } })
// Opening Balance
export const getOpeningBalances = () => api.get('/opening-balances')
export const createOpeningBalance = (data) => api.post('/opening-balances', data)
export const updateOpeningBalance = (id, data) => api.put(`/opening-balances/${id}`, data)
export const deleteOpeningBalance = (id) => api.delete(`/opening-balances/${id}`)
// Finance Query (财务查询 API - Phase 3)
export const getTrialBalance = (params) => api.get('/finance/reports/trial-balance', { params })
export const getJournalMoves = (params) => api.get('/finance/journal/moves', { params })
export const getJournalMove = (id) => api.get(`/finance/journal/moves/${id}`)
export const getPartnerReceivable = (partnerId, params) => api.get(`/finance/receivable/partner/${partnerId}`, { params })
export default {
  getOverview, getTrend,
  getBalanceSheet, getIncomeStatement, getFinancialSummary, getCWBBXQYKJZZ,
  getReconciliationSummary,
  getCashFlowStatement, getCashFlowTransactions, createCashFlowTransaction,
  getOpeningBalances, createOpeningBalance, updateOpeningBalance, deleteOpeningBalance,
  getTrialBalance, getJournalMoves, getJournalMove, getPartnerReceivable,
  reverseCashFlowTransaction, monthClose, monthClosePreview,
}