import api from './index'

export const listIntakes = (params) => api.get('/intakes', { params })
export const getIntake = (id) => api.get(`/intakes/${id}`)
export const uploadIntake = (formData) => api.post('/intakes/upload', formData)
export const updateIntake = (id, data) => api.patch(`/intakes/${id}`, data)
export const postIntake = (id) => api.post(`/intakes/${id}/post`)
export const extractIntake = (id) => api.post(`/intakes/${id}/extract`)
export const fetchIntakeFile = (id) => api.get(`/intakes/${id}/file`, { responseType: 'blob' })
export const getBusiness = (id) => api.get(`/intakes/${id}/business`)
export const saveBusinessFacts = (id, data) => api.patch(`/intakes/${id}/business/facts`, data)
export const previewBusiness = (id) => api.post(`/intakes/${id}/business/preview`)
export const executeBusiness = (id, previewToken) => api.post(`/intakes/${id}/business/execute`, { preview_token: previewToken })

export default {
  listIntakes,
  getIntake,
  uploadIntake,
  updateIntake,
  postIntake,
  extractIntake,
  fetchIntakeFile,
  getBusiness, saveBusinessFacts, previewBusiness, executeBusiness,
}
