import api from './index'
export const getBusinessFacts = asOf => api.get('/business-facts', { params: { as_of: asOf } })
export const recordBusinessFact = data => api.post('/business-facts', data)
