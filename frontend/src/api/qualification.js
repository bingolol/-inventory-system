import api from './index'

// 小微资格期间事实：维护 + 共用取数入口
// 取数端点 /accounts/{id}/qualification 返回 resolver 结果，
// 前端与 AI 助手共用，不在页面各自判优惠。
export const listQualificationFacts = (accountId) => api.get(`/accounts/${accountId}/qualification-facts`)
export const createQualificationFact = (accountId, data) => api.post(`/accounts/${accountId}/qualification-facts`, data)
export const updateQualificationFact = (accountId, factId, data) => api.put(`/accounts/${accountId}/qualification-facts/${factId}`, data)
export const deleteQualificationFact = (accountId, factId) => api.delete(`/accounts/${accountId}/qualification-facts/${factId}`)
export const resolveQualification = (accountId, refDate) => api.get(`/accounts/${accountId}/qualification`, { params: { ref_date: refDate } })

export default { listQualificationFacts, createQualificationFact, updateQualificationFact, deleteQualificationFact, resolveQualification }
