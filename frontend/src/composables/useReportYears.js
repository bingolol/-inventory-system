import { ref } from 'vue'
import accountsApi from '../api/accounts'
import { useAccountStore } from '../stores/account'
import { currentYear, generateYears } from '../utils/date'

/**
 * 报表年份下拉（缺陷 D-06）：下限取账本身份基线年，而不是固定回溯 N 年。
 *
 * 后端按业务日期解析纳税人身份，早于基线的属期一律 409（不猜历史身份，这是对的）。
 * 前端若给出早于基线的年份，用户一选就必然失败。这里用身份历史里未被取代的
 * 最早生效日作为基线；取不到时退回当年，不提供必失败的可选项。
 */
export function useReportYears(endOffset = 0) {
  const accountStore = useAccountStore()
  const years = ref([])

  const loadYears = async () => {
    const accountId = accountStore.currentAccountId
    let baselineYear = currentYear()
    if (accountId) {
      try {
        const records = await accountsApi.getTaxpayerIdentities(accountId)
        const baseline = (records || [])
          .filter(record => record.superseded_by_id == null && record.effective_date)
          .map(record => Number(String(record.effective_date).slice(0, 4)))
          .sort((a, b) => a - b)[0]
        // 未来生效日不进入下拉：基线晚于当年时以当年为下限
        if (baseline) baselineYear = Math.min(baselineYear, baseline)
      } catch { /* 基线取不到时保留当年下限，不阻塞报表查询 */ }
    }
    years.value = generateYears(Math.min(0, baselineYear - currentYear()), endOffset)
  }

  return { years, loadYears }
}
