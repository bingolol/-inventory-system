import api from './index'

export const listReportVersions = () => api.get('/report-versions')
export const getReportVersion = id => api.get(`/report-versions/${id}`)
export const saveReportVersion = data => api.post('/report-versions', data)
