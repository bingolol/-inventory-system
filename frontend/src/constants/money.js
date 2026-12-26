// 金额口径常量：与后端 utils.price.MONEY_TOLERANCE 同值（1 分），
// 前端判定余额是否平衡只引用这里，不在组件里散写 0.01。
// tests/unit/test_money_tolerance.py 校验两侧数值一致。
export const MONEY_TOLERANCE = 0.01

/**
 * 读取金额字段：缺失/空串返回 null，不静默当 0（空不是 0）。
 * 用于表单回填与展示前转换；计算合计时由调用方明确决定空值是否按 0 参与。
 */
export function amountOrNull(value) {
  if (value === null || value === undefined || value === '') return null
  const num = Number(value)
  return Number.isNaN(num) ? null : num
}
