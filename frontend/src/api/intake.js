import api from './index'
export const listIntakes = (params) => api.get('/intakes', { params })
export const uploadIntake = (formData) => api.post('/intakes/upload', formData)
export const updateIntake = (id, data) => api.patch(`/intakes/${id}`, data)
export const extractIntake = (id) => api.post(`/intakes/${id}/extract`)
export const deleteIntake = (id) => api.delete(`/intakes/${id}`)
export const fetchIntakeFile = (id) => api.get(`/intakes/${id}/file`, { responseType: 'blob' })
export const getBusiness = (id) => api.get(`/intakes/${id}/business`)
export const saveBusinessFacts = (id, data) => api.patch(`/intakes/${id}/business/facts`, data)
export const previewBusiness = (id) => api.post(`/intakes/${id}/business/preview`)
export const executeBusiness = (id, previewToken) => api.post(`/intakes/${id}/business/execute`, { preview_token: previewToken })
export default {
  listIntakes,
  uploadIntake,
  updateIntake,
  extractIntake, deleteIntake,
  fetchIntakeFile,
  getBusiness, saveBusinessFacts, previewBusiness, executeBusiness,
}