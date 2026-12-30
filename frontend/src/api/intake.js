import api from './index'

// 资料变动后广播事件，侧栏徽标据此刷新待整理数量（收件箱页面之外也能及时更新）
export const INTAKE_CHANGED_EVENT = 'intake-changed'
const notifyIntakeChanged = () => window.dispatchEvent(new CustomEvent(INTAKE_CHANGED_EVENT))
const withNotify = (promise) => promise.then((value) => { notifyIntakeChanged(); return value })

export const listIntakes = (params,scope) => api.get('/intakes', {...scope,params})
export const uploadIntake = (formData,scope) => withNotify(api.post('/intakes/upload',formData,scope))
export const updateIntake = (id,data,scope) => withNotify(api.patch(`/intakes/${id}`,data,scope))
export const updateIntakeNotes = (id,data,scope) => withNotify(api.patch(`/intakes/${id}/notes`,data,scope))
export const extractIntake = (id,scope) => withNotify(api.post(`/intakes/${id}/extract`,null,scope))
export const deleteIntake = (id,scope) => withNotify(api.delete(`/intakes/${id}`,scope))
export const fetchIntakeFile = (id, scope) => api.get(`/intakes/${id}/file`, { ...scope, responseType: 'blob' })
export const getBusiness = (id,scope) => api.get(`/intakes/${id}/business`,scope)
export const saveBusinessFacts = (id,data,scope) => withNotify(api.patch(`/intakes/${id}/business/facts`,data,scope))
export const previewBusiness = (id,scope) => api.post(`/intakes/${id}/business/preview`,null,scope)
export const executeBusiness = (id,previewToken,scope) => withNotify(api.post(`/intakes/${id}/business/execute`,{preview_token:previewToken},scope))
export default {
  listIntakes,
  uploadIntake,
  updateIntake,
  updateIntakeNotes,
  extractIntake, deleteIntake,
  fetchIntakeFile,
  getBusiness, saveBusinessFacts, previewBusiness, executeBusiness,
}
