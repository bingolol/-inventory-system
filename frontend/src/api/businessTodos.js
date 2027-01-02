import api from './index'
export const getBusinessTodos = (asOf,scope) => api.get('/business-todos', { ...scope,params: { as_of: asOf } })
export const saveTodoDecision = (data,scope) => api.post('/business-todos/decision', data,scope)
