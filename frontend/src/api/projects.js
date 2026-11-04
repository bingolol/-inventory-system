import api from './index'
// 项目成本归集台账（#167）
export const getProjects = (params) => api.get('/projects', { params })
export const getProjectCostEntries = (id, params) => api.get(`/projects/${id}/cost-entries`, { params })
export const getProjectTransfers = (id) => api.get(`/projects/${id}/transfers`)
export const createProject = (data) => api.post('/projects', data)
export const createProjectIssue = (data) => api.post('/projects/issues', data)
export const createProjectCostEntry = (data) => api.post('/projects/cost-entries', data)
export const transferProjectCost = (data) => api.post('/projects/transfers', data)
export const reverseProjectCostTransfer = (data) => api.post('/projects/transfers/reverse', data)
export default {
  getProjects,
  getProjectCostEntries,
  getProjectTransfers,
  createProject,
  createProjectIssue,
  createProjectCostEntry,
  transferProjectCost,
  reverseProjectCostTransfer,
}
