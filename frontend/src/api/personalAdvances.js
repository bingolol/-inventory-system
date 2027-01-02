import api from './index'
// 其他应付款/个人垫付
export const getPersonalAdvances = (params, scope) => api.get('/personal-advances', { ...scope,params })
export const getPersonalAdvanceTotals = scope => api.get('/personal-advances/totals', scope)
export const createPersonalAdvance = (data, scope) => api.post('/personal-advances', data, scope)
export const repayPersonalAdvance = (id, data) => api.post(`/personal-advances/${id}/repay`, data)
export const reversePersonalAdvance = (id) => api.post(`/personal-advances/${id}/reverse`)
export const listPersonalAdvanceRepayments = (id) => api.get(`/personal-advances/${id}/repayments`)
export const reversePersonalAdvanceRepayment = (advanceId, repaymentId) =>
  api.post(`/personal-advances/${advanceId}/repayments/${repaymentId}/reverse`)
// 待分配偿还：关联已有支出流水生成凭证，不新建银行支出
export const getUnallocatedRepayments = scope => api.get('/personal-advances/repayments/unallocated', scope)
export const createUnallocatedRepayment = (data) => api.post('/personal-advances/repayments/unallocated', data)
export const reverseUnallocatedRepayment = (repaymentId, scope) =>
  api.post(`/personal-advances/repayments/${repaymentId}/reverse`, undefined, scope)
export default {
  getPersonalAdvances,
  getPersonalAdvanceTotals,
  createPersonalAdvance,
  repayPersonalAdvance,
  reversePersonalAdvance,
  listPersonalAdvanceRepayments,
  reversePersonalAdvanceRepayment,
  getUnallocatedRepayments,
  createUnallocatedRepayment,
  reverseUnallocatedRepayment,
}