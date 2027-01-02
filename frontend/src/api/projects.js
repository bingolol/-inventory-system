import api from './index'
// 项目成本归集台账（#167）
export const getProjects = (params) => api.get('/projects', { params })
// 可关联到项目的硬件垫付单候选（#290）：借方 4001、未冲红、有凭证、尚未被归集
export const getCollectableAdvances = scope => api.get('/projects/collectable-advances',scope)
export const getProjectCostEntries = (id, params, scope) => api.get(`/projects/${id}/cost-entries`, { ...scope, params })
export const getProjectTransfers = (id, scope) => api.get(`/projects/${id}/transfers`, scope)
export const createProject = (data) => api.post('/projects', data)
export const createProjectIssue = (data) => api.post('/projects/issues', data)
export const createProjectCostEntry = (data,scope) => api.post('/projects/cost-entries', data,scope)
export const confirmProjectLabor = (entryId, data) => api.post(`/projects/cost-entries/${entryId}/confirm-labor`, data)
export const transferProjectCost = (data, scope) => api.post('/projects/transfers', data, scope)
export const reverseProjectCostTransfer = (data, scope) => api.post('/projects/transfers/reverse', data, scope)
export default {
  getProjects,
  getCollectableAdvances,
  getProjectCostEntries,
  getProjectTransfers,
  createProject,
  createProjectIssue,
  createProjectCostEntry,
  confirmProjectLabor,
  transferProjectCost,
  reverseProjectCostTransfer,
}
