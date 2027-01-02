import api from './index'
// Expenses
export const getExpenses = (params, scope) => api.get('/expenses', { ...scope, params })
export const createExpense = (data, scope) => api.post('/expenses', data, scope)
export const reverseExpense = (id, cashHandling = 'reject') =>
  api.post(`/expenses/${id}/reverse`, null, { params: { cash_handling: cashHandling } })
// 周期费用计划（防漏录）：计划只是用户声明，不自动生成费用或付款
export const getRecurringPlans = scope => api.get('/recurring-expense-plans', scope)
export const createRecurringPlan = (data) => api.post('/recurring-expense-plans', data)
export const getRecurringGaps = (period, scope) => api.get('/recurring-expense-plans/gaps', { ...scope, params: { period } })
export const markRecurringPeriod = (data, scope) => api.post('/recurring-expense-plans/periods', data, scope)
// 跨期补记关联：把一张已有费用单按原属期批量关联到计划；撤销为软撤销留痕
export const linkPlanExpense = (data, scope) => api.post('/recurring-expense-plans/links', data, scope)
export const unlinkPlanPeriod = (data, scope) => api.post('/recurring-expense-plans/links/cancel', data, scope)
export default {
  getExpenses, createExpense,
  reverseExpense,
  getRecurringPlans, createRecurringPlan, getRecurringGaps, markRecurringPeriod,
  linkPlanExpense, unlinkPlanPeriod,
}