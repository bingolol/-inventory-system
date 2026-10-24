import { computed } from 'vue'
import { isSameMonth } from '../utils/date'

/**
 * 本月合计 computed（统一入口）
 *
 * 替代各页逐字复制的 `filter(isSameMonth).reduce` 写法。
 *
 * @param {Ref<Array>} listRef - 列表 ref
 * @param {string|Function} getDate - 取业务日期的字段名，或 (item) => date（双模式页面用函数）
 * @param {string} [amountField='amount'] - 金额字段
 */
export function useMonthTotal(listRef, getDate, amountField = 'amount') {
  return computed(() => listRef.value
    .filter(i => isSameMonth(typeof getDate === 'function' ? getDate(i) : i[getDate]))
    .reduce((s, i) => s + (Number(i[amountField]) || 0), 0))
}
