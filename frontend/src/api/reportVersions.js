import api from './index'

export const listReportVersions = () => api.get('/report-versions')
export const getReportVersion = id => api.get(`/report-versions/${id}`)
export const saveReportVersion = data => api.post('/report-versions', data)
export const reviewReportEvidence = data => api.post('/report-versions/evidence/review', data)
export const declareReportSubmission = data => api.post('/report-versions/declaration', data)
export const recordReportArchive = (id, data) => api.post(`/report-versions/${id}/archive`, data)
export const attachReportEvidence = (id, kind, file) => {
  const form = new FormData()
  form.append('kind', kind)
  form.append('file', file)
  return api.post(`/report-versions/${id}/evidence`, form)
}
const templateForm = (template, fingerprint) => {
  const form = new FormData()
  form.append('template', template)
  if (fingerprint) form.append('expected_fingerprint', fingerprint)
  return form
}
export const previewVersionExport = (id, template) => api.post(`/report-versions/${id}/export/preview`, templateForm(template))
async function blobRequest(request) {
  try { return await request() } catch (error) {
    if (error.response?.data instanceof Blob) {
      try { error.response.data = JSON.parse(await error.response.data.text()) } catch { /* 交统一处理器显示默认错误 */ }
    }
    throw error
  }
}
export const exportVersion = (id, template, fingerprint) => blobRequest(() => api.post(`/report-versions/${id}/export`, templateForm(template, fingerprint), { responseType: 'blob' }))
export const downloadReportEvidence = (id, evidenceId) => blobRequest(() => api.get(`/report-versions/${id}/evidence/${evidenceId}/file`, { responseType: 'blob' }))
