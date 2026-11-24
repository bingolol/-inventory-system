/**
 * 属期合法边界（季度 1–4、月份 1–12）
 *
 * 属期是「月份 / 季度 / 年份」三元组，合法性判据只有这一处：
 * 上界是日历事实（一年 4 个季度、12 个月），下界由账本身份基线派生。
 * 页面与取数口不得各写一套 `Math.min/Math.max`——漏掉上界时 `quarter=99`
 * 会一路带到请求里，后端按属期解析身份时直接 409，前端还显示「第 99 季度」。
 */

export const QUARTER_MIN = 1
export const QUARTER_MAX = 4
export const MONTH_MIN = 1
export const MONTH_MAX = 12

/**
 * 收紧季度：先取下界（基线季度），再取上界 4；非数字/空值回落到下界。
 * @param {*} value 读到的原始值（路由参数、下拉值、初始值）
 * @param {number} [minQuarter=1] 该年允许的最小季度（基线年当季）
 */
export function clampQuarter(value, minQuarter = QUARTER_MIN) {
  const floor = Math.min(Math.max(Math.trunc(Number(minQuarter)) || QUARTER_MIN, QUARTER_MIN), QUARTER_MAX)
  const numeric = Math.trunc(Number(value))
  if (!Number.isFinite(numeric)) return floor
  return Math.min(QUARTER_MAX, Math.max(numeric, floor))
}

/**
 * 收紧月份：下界是基线月，上界 12。
 * @param {*} value
 * @param {number} [minMonth=1]
 */
export function clampMonth(value, minMonth = MONTH_MIN) {
  const floor = Math.min(Math.max(Math.trunc(Number(minMonth)) || MONTH_MIN, MONTH_MIN), MONTH_MAX)
  const numeric = Math.trunc(Number(value))
  if (!Number.isFinite(numeric)) return floor
  return Math.min(MONTH_MAX, Math.max(numeric, floor))
}

/** 季度 → 该季度起始月（1→1、2→4、3→7、4→10） */
export const quarterStartMonth = (quarter) => (clampQuarter(quarter) - 1) * 3 + 1

/** 月份 → 所属季度 */
export const monthQuarter = (month) => Math.ceil(clampMonth(month) / 3)
