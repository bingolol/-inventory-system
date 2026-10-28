import api from './index'

// #34：规则正文不复制到下钻结果，按 rule_id 读取现有知识规则接口。
export const getKnowledgeRule = (ruleId, params) =>
  api.get(`/knowledge/rules/${encodeURIComponent(ruleId)}`, { params })
