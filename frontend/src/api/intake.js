import api from './index'

// 资料变动后广播事件，侧栏徽标据此刷新待整理数量（收件箱页面之外也能及时更新）
export const INTAKE_CHANGED_EVENT = 'intake-changed'
const notifyIntakeChanged = () => window.dispatchEvent(new CustomEvent(INTAKE_CHANGED_EVENT))
const withNotify = (promise) => promise.then((value) => { notifyIntakeChanged(); return value })

export const listIntakes = (params) => api.get('/intakes', { params })
export const uploadIntake = (formData) => withNotify(api.post('/intakes/upload', formData))
export const updateIntake = (id, data) => withNotify(api.patch(`/intakes/${id}`, data))
export const updateIntakeNotes = (id, data) => withNotify(api.patch(`/intakes/${id}/notes`, data))
export const extractIntake = (id) => withNotify(api.post(`/intakes/${id}/extract`))
export const deleteIntake = (id) => withNotify(api.delete(`/intakes/${id}`))
export const fetchIntakeFile = (id) => api.get(`/intakes/${id}/file`, { responseType: 'blob' })
export const getBusiness = (id) => api.get(`/intakes/${id}/business`)
export const saveBusinessFacts = (id, data) => withNotify(api.patch(`/intakes/${id}/business/facts`, data))
export const previewBusiness = (id) => api.post(`/intakes/${id}/business/preview`)
export const executeBusiness = (id, previewToken) => withNotify(api.post(`/intakes/${id}/business/execute`, { preview_token: previewToken }))
export default {
  listIntakes,
  uploadIntake,
  updateIntake,
  updateIntakeNotes,
  extractIntake, deleteIntake,
  fetchIntakeFile,
  getBusiness, saveBusinessFacts, previewBusiness, executeBusiness,
}
