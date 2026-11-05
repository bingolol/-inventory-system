// 报表接口 trace 读数的归一化与组成项展示（#266）。
// trace=true 时金额键是 {value, contributions} 嵌套读数，其余键是标量；
// 这里把两种形状归一成「标量值 + 组成项数组」，界面不猜第三种形状。
import { SOURCE_REF_GAP_TEXT, sourceRefLabel } from './reportFill'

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
// trace 明细不含单条金额，金额不在此拼装，合计以行金额为准。
export function contributionLineText(item, enums = null) {
  if (!item) return ''
  const type = sourceRefLabel(item.source_model || item.source_type, enums)
  const reference = item.move_name || SOURCE_REF_GAP_TEXT
  const date = item.move_date || '日期待补'
  return `${type} · ${reference} · ${date}`
}
