import api from './index'

export const listReportVersions = scope => api.get('/report-versions',scope)
export const getReportVersion = (id,scope) => api.get(`/report-versions/${id}`,scope)
export const saveReportVersion = (data,scope) => api.post('/report-versions', data,scope)
export const reviewReportEvidence = (data,scope) => api.post('/report-versions/evidence/review', data,scope)
export const declareReportSubmission = (data,scope) => api.post('/report-versions/declaration', data,scope)
export const recordReportArchive = (id,data,scope) => api.post(`/report-versions/${id}/archive`, data,scope)
export const attachReportEvidence = (id,kind,file,scope) => {
  const form = new FormData()
  form.append('kind', kind)
  form.append('file', file)
  return api.post(`/report-versions/${id}/evidence`, form,scope)
}
const templateForm = (template, fingerprint) => {
  const form = new FormData()
  form.append('template', template)
  if (fingerprint) form.append('expected_fingerprint', fingerprint)
  return form
}
export const previewVersionExport = (id, template,scope) => api.post(`/report-versions/${id}/export/preview`, templateForm(template),scope)
async function blobRequest(request) {
  try { return await request() } catch (error) {
    if (error.response?.data instanceof Blob) {
      try { error.response.data = JSON.parse(await error.response.data.text()) } catch { /* 交统一处理器显示默认错误 */ }
    }
    throw error
  }
}
export const exportVersion = (id, template, fingerprint,scope) => blobRequest(() => api.post(`/report-versions/${id}/export`, templateForm(template, fingerprint), { ...scope,responseType: 'blob' }))
export const downloadReportEvidence = (id, evidenceId,scope) => blobRequest(() => api.get(`/report-versions/${id}/evidence/${evidenceId}/file`, { ...scope,responseType: 'blob' }))
