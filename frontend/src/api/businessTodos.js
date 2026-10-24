import api from './index'
export const getBusinessTodos = asOf => api.get('/business-todos', { params: { as_of: asOf } })
export const saveTodoDecision = data => api.post('/business-todos/decision', data)
