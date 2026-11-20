// 报表接口 trace 读数的归一化与组成项展示（#266）。
// trace=true 时金额键是 {value, contributions} 嵌套读数，其余键是标量；
// 这里把两种形状归一成「标量值 + 组成项数组」，界面不猜第三种形状。
import { SOURCE_REF_GAP_TEXT, sourceRefLabel } from './reportFill'
import { formatMoney } from './format'

export function normalizeTraceReadings(payload) {
  const values = {}
  const contributions = {}
  for (const [key, entry] of Object.entries(payload || {})) {
    if (entry && typeof entry === 'object' && !Array.isArray(entry) && 'value' in entry) {
      values[key] = entry.value
      contributions[key] = Array.isArray(entry.contributions) ? entry.contributions : []
    } else {
      values[key] = entry
      contributions[key] = []
    }
  }
  return { values, contributions }
}

// 组成项一行的可读文案：单据类型走 /api/enums 的 source_ref_types 标签（唯一入口）；
// 编号取凭证号，没有可读单号就落显式缺口，不显示数据库主键（#237 口径）。
// 金额是后端算好的单条净贡献（与行值同源），null 表示该来源没有单条金额
// （期初兜底、聚合口径、被截断的重分类），落显式缺口不在前端猜。
export const CONTRIBUTION_AMOUNT_GAP_TEXT = '金额待回查'

// 业务票面明细列（biz_doc_no/biz_counterparty/biz_date）的缺口文案：
// 后端解析不到票面事实时字段为 null，前端落显式缺口不编造票号与往来方。
export const CONTRIBUTION_COUNTERPARTY_GAP_TEXT = '往来方待回查'
export const CONTRIBUTION_DATE_GAP_TEXT = '日期待补'

export function contributionLineText(item, enums = null) {
  if (!item) return ''
  const type = sourceRefLabel(item.source_model || item.source_type, enums)
  const reference = item.move_name || SOURCE_REF_GAP_TEXT
  const date = item.move_date || CONTRIBUTION_DATE_GAP_TEXT
  const amount = item.amount == null ? CONTRIBUTION_AMOUNT_GAP_TEXT : formatMoney(item.amount)
  return `${type} · ${reference} · ${date} · ${amount}`
}
