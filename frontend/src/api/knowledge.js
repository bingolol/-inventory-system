import api from './index'

// #34/#37：规则正文不复制到下钻结果或其他文档，按 rule_id 读取现有知识规则接口。
export const getKnowledgeRule = (ruleId, params) =>
  api.get(`/knowledge/rules/${encodeURIComponent(ruleId)}`, { params })

export const listKnowledgeRules = (params) =>
  api.get('/knowledge/rules', { params })

export const getKnowledgeCoverage = (params) =>
  api.get('/knowledge/coverage', { params })

export const getKnowledgeGaps = (params) =>
  api.get('/knowledge/gaps', { params })
