/**
 * 后端 L1 分层字段名（`*_l1`）↔ 前端业务字段名的唯一映射处
 *
 * 后端字段带 `_l1` 后缀（L1 = 外部输入层，见 CONTEXT.md 数据层级），页面只说业务概念。
 * 读侧把 `_l1` 剥成业务名，写侧把业务名补成 `_l1`，两边都只在这里发生。
 * 按白名单逐字段声明，不做「有 _l1 就自动剥」的推断——推断会把后端新增字段静默带进前端。
 */

/**
 * 读侧：按白名单把后端字段翻成业务字段名。
 * 缺值保持 null（缺证不是 0）；数值转成 number 时保留 null。
 * @param {object|null} row 后端响应行
 * @param {Record<string, string>} fields 业务名 → 后端名
 * @returns {object|null}
 */
export function readL1Fields(row, fields) {
  if (row === null || row === undefined) return null
  const out = {}
  for (const [businessKey, backendKey] of Object.entries(fields)) {
    const value = row[backendKey]
    if (value === null || value === undefined || value === '') {
      out[businessKey] = null
      continue
    }
    const numeric = Number(value)
    out[businessKey] = Number.isFinite(numeric) ? numeric : value
  }
  return out
}

/**
 * 写侧：按白名单把业务字段补成后端字段名。
 * @param {object} business
 * @param {Record<string, string>} fields 业务名 → 后端名
 */
export function writeL1Fields(business, fields) {
  const payload = {}
  for (const [businessKey, backendKey] of Object.entries(fields)) {
    payload[backendKey] = business[businessKey]
  }
  return payload
}

/** 后端字段名 → 业务字段名（用于把 unverified_fields 这类字段名清单翻成业务名） */
export function businessNameOf(backendKey, fields) {
  for (const [businessKey, name] of Object.entries(fields)) {
    if (name === backendKey) return businessKey
  }
  return backendKey
}
