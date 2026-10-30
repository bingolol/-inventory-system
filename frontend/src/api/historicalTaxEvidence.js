import api from './index'

export const getHistoricalTaxEvidence = (params, config = {}) => api.get('/historical-tax-evidence', { params, ...config })
export const recordHistoricalTaxEvidence = (data, config = {}) => api.post('/historical-tax-evidence', data, config)

export default { getHistoricalTaxEvidence, recordHistoricalTaxEvidence }
