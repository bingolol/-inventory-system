import api from './index'
// Expenses
export const getExpenses = (params) => api.get('/expenses', { params })
export const createExpense = (data) => api.post('/expenses', data)
export const updateExpense = (id, data) => api.put(`/expenses/${id}`, data)
export const reverseExpense = (id) => api.post(`/expenses/${id}/reverse`)
// 周期费用计划（防漏录）：计划只是用户声明，不自动生成费用或付款
export const getRecurringPlans = () => api.get('/recurring-expense-plans')
export const createRecurringPlan = (data) => api.post('/recurring-expense-plans', data)
export const getRecurringGaps = (period) => api.get('/recurring-expense-plans/gaps', { params: { period } })
export const markRecurringPeriod = (data) => api.post('/recurring-expense-plans/periods', data)
export default {
  getExpenses, createExpense, updateExpense,
  reverseExpense,
  getRecurringPlans, createRecurringPlan, getRecurringGaps, markRecurringPeriod,
}