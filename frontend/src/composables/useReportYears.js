import { ref } from 'vue'
import accountsApi from '../api/accounts'
import { useAccountStore } from '../stores/account'
import { currentYear, generateYears } from '../utils/date'

/**
 * 报表属期可选项（缺陷 SS-D06）：年份、月份、季度都必须取账本身份基线。
 *
 * 后端按业务日期解析纳税人身份，早于基线的属期一律 409（不猜历史身份，这是对的）。
 * 只压年份不够：基线是 2025-12-01 时，2025 年 11 月仍然会被选出来，一查就 409。
 * 这里把基线拆成年 + 月，年份、月份、季度共用同一个下限：
 * - 月份：基线当年的起点是基线月，之后各年从 1 月起；
 * - 季度：包含基线月的那个季度（季度末不早于基线日即可解析）。
 * 取不到基线时退回当年 + 1 月起，不提供必失败的可选项。
 */
export function useReportYears(endOffset = 0) {
  const accountStore = useAccountStore()
  const years = ref([])
  // { year, month }：能解析身份的最早属期；null 表示未取到基线
  const baseline = ref(null)

  const loadYears = async () => {
    const accountId = accountStore.currentAccountId
    let baselineDate = null
    if (accountId) {
      try {
        const records = await accountsApi.getTaxpayerIdentities(accountId)
        baselineDate = (records || [])
          .filter(record => record.superseded_by_id == null && record.effective_date)
          .map(record => String(record.effective_date).slice(0, 10))
          .filter(value => /^\d{4}-\d{2}-\d{2}$/.test(value))
          .sort()[0] || null
      } catch { /* 基线取不到时保留当年下限，不阻塞报表查询 */ }
    }

    if (baselineDate) {
      const [year, month] = baselineDate.split('-').map(Number)
      // 未来生效日不进入下拉：基线晚于当年时以当年 1 月为下限
      baseline.value = year > currentYear()
        ? { year: currentYear(), month: 1 }
        : { year, month }
    } else {
      baseline.value = null
    }

    const floorYear = baseline.value ? baseline.value.year : currentYear()
    years.value = generateYears(Math.min(0, floorYear - currentYear()), endOffset)
  }

  // 基线年之前的属期不存在；基线年内的下限是基线月，其余年份从 1 月起。
  const firstMonthOf = (year) => (
    baseline.value && Number(year) === baseline.value.year ? baseline.value.month : 1
  )
  const monthsOf = (year) => {
    const start = firstMonthOf(year)
    return Array.from({ length: 13 - start }, (_, index) => start + index)
  }
  const firstQuarterOf = (year) => Math.ceil(firstMonthOf(year) / 3)
  const quartersOf = (year) => {
    const start = firstQuarterOf(year)
    return Array.from({ length: 5 - start }, (_, index) => start + index)
  }
  const clampMonth = (year, month) => Math.max(Number(month) || 1, firstMonthOf(year))
  const clampQuarter = (year, quarter) => Math.max(Number(quarter) || 1, firstQuarterOf(year))

  return {
    years, baseline, loadYears,
    monthsOf, quartersOf, firstMonthOf, firstQuarterOf, clampMonth, clampQuarter,
  }
}
