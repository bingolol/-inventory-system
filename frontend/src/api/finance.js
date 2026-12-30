import api from './index'
// Reports (业务报表)
export const getOverview = () => api.get('/reports/overview')
export const getTrend = (params) => api.get('/reports/trend', { params })
// Financial Reports (财务报表)
export const getBalanceSheet = (date, { trace } = {}) => api.get('/financial-reports/balance-sheet', { params: { date, ...(trace ? { trace: true } : {}) } })
export const getIncomeStatement = (startDate, endDate, { trace } = {}) => api.get('/financial-reports/income-statement', { params: { start_date: startDate, end_date: endDate, ...(trace ? { trace: true } : {}) } })
export const getFinancialSummary = (date) => api.get('/financial-reports/financial-summary', { params: { date } })
export const getCWBBXQYKJZZ = (reportType, date, { reconcile } = {},scope) => api.get('/financial-reports/cwbb-xqykjzz', { ...scope,params: { report_type: reportType, date, ...(reconcile ? { reconcile: true } : {}) } })
// Cash Flows
// 核对结果（只读）：报表页、月结预览与助手共用同一份（四行分项）
export const getReconciliationSummary = (date) => api.get('/accounting/reconciliation-summary', { params: date ? { date } : {} })
export const getCashFlowStatement = (startDate, endDate) => api.get('/cash-flows/statement', { params: { start_date: startDate, end_date: endDate } })
export const getCashFlowTransactions = (params) => api.get('/cash-flows/transactions', { params })
export const createCashFlowTransaction = (data, scope) => api.post('/cash-flows/transactions', data, scope)
export const reverseCashFlowTransaction = (id) => api.post(`/cash-flows/transactions/${id}/reverse`)
// Month Close
// require_confirm 由前端显式给出：默认 true，存在未结转项目成本时后端先返回 409
// MONTH_END_CONFIRM_REQUIRED；只有用户针对该项确认后才传 false。不吃后端默认值
//（后端默认 false 是给直连调用保留的旧语义）。
export const monthClose = (period,{requireConfirm=true,force=false,reason,expectedPeriodId,expectedCloseMoveIds,scope}={})=>
  api.post('/finance/month-close',{period,require_confirm:requireConfirm,...(force?{force:true,reason,expected_period_id:expectedPeriodId,expected_close_move_ids:expectedCloseMoveIds}:{})},scope)
// 月结预检（只读）：阻断项/已月结状态/银行对账状态/待核事项，执行前先读它
export const monthClosePreview=(period,scope)=>api.get('/finance/month-close/preview',{...scope,params:{period}})
// Opening Balance（历史记录只读：PUT/DELETE 被后端只读保护拦截，更正走预览 + 正式创建接口）
export const getOpeningBalances = (scope) => api.get('/opening-balances', scope)
export const getOpeningBalanceById = (id, scope) => api.get('/opening-balances/' + id, scope)
export const createOpeningBalance = (data, scope) => api.post('/opening-balances', data, scope)
export const previewOpeningCorrection = (data, scope) => api.post('/opening-balances/preview', data, scope)
export const bindOpeningBankAllocations = (id, data, scope) => api.post('/opening-balances/' + id + '/bind-banks', data, scope)
// Finance Query (财务查询 API - Phase 3)
export const getTrialBalance = (params) => api.get('/finance/reports/trial-balance', { params })
export const getJournalMoves = (params) => api.get('/finance/journal/moves', { params })
export const getJournalMove = (id,scope) => api.get(`/finance/journal/moves/${id}`,scope)
export const getPartnerReceivable = (partnerId, params) => api.get(`/finance/receivable/partner/${partnerId}`, { params })
export default {
  getOverview, getTrend,
  getBalanceSheet, getIncomeStatement, getFinancialSummary, getCWBBXQYKJZZ,
  getReconciliationSummary,
  getCashFlowStatement, getCashFlowTransactions, createCashFlowTransaction,
  getOpeningBalances, getOpeningBalanceById, createOpeningBalance, previewOpeningCorrection, bindOpeningBankAllocations,
  getTrialBalance, getJournalMoves, getJournalMove, getPartnerReceivable,
  reverseCashFlowTransaction, monthClose, monthClosePreview,
}