import { formatMoney } from './format'

/**
 * 看板数值的 null 三态（#338 / #355）
 *
 * null 表示这个字段没取到数（请求失败或响应缺键），不能折叠成 0 冒充真实数据；
 * 「还没回来」与「回来了没值」也要分开——数据到达前先宣称取数失败是在宣称一个
 * 尚未发生的错误。三种状态、两段文案只在这里定义，页面不再各写一份。
 */
export const METRIC_PENDING = '取数中…', METRIC_FAILED = '取数失败'

/**
 * @param {*} value 指标值；null/undefined 表示没取到
 * @param {boolean} loading 取数是否仍在进行
 * @param {(value: *) => *} [format] 有值时的格式化函数，缺省原样返回
 */
export function metricText(value, loading, format) {
  if (value === null || value === undefined) return loading ? METRIC_PENDING : METRIC_FAILED
  return format ? format(value) : value
}

export const moneyText = (value, loading) => metricText(value, loading, formatMoney)

export const unitText = (value, unit, loading) => metricText(value, loading, (v) => `${v} ${unit}`)
