import { computed, ref, watch, getCurrentScope, onScopeDispose } from 'vue'
import accountsApi from '../api/accounts'
import { useAccountStore } from '../stores/account'
import { currentYear, currentQuarter, currentMonth, generateYears } from '../utils/date'
import { clampMonth, clampQuarter } from '../utils/periodBounds'

/**
 * 报表属期选择器（缺陷 SS-D06）
 *
 * 后端按业务日期解析纳税人身份，早于账本身份基线的属期一律 409（不猜历史身份，这是对的）。
 * 本模块拥有「属期永远合法」这条不变量：调用方只读写年 / 季 / 月，
 * 越界值在读取时就已被收进基线允许的范围，调用方不必知道基线存在，
 * 也不必记得在发请求前收紧。
 *
 * 基线（账本最早的身份生效日）是异步取来的，时序封在模块内部：
 * - 未就绪时下限是当年 1 月，不会提供必失败的属期；
 * - 就绪后同一份取值自动收紧到基线年 / 基线月，调用方不需要再动一次。
 * 首屏就要显示正确属期时 `await ready()`，等不到也不会越界。
 *
 * 基线按账本共享：同一页面里同时构造的两个属期（如增值税的季度与月度）
 * 只发一次请求；请求落地后共享作废，下次进页面重新取，不拿旧账本的身份凑数。
 */

const baselineCache = { accountId: undefined, promise: null, pending: false }

async function fetchBaseline(accountId) {
  if (!accountId) return null
  try {
    const records = await accountsApi.getTaxpayerIdentities(accountId)
    const earliest = (records || [])
      .filter(record => record.superseded_by_id == null && record.effective_date)
      .map(record => String(record.effective_date).slice(0, 10))
      .filter(value => /^\d{4}-\d{2}-\d{2}$/.test(value))
      .sort()[0]
    if (!earliest) return null
    const [year, month] = earliest.split('-').map(Number)
    // 未来生效日不进入下拉：基线晚于当年时以当年 1 月为下限
    return year > currentYear() ? { year: currentYear(), month: 1 } : { year, month }
  } catch {
    // 基线取不到时保留当年下限，不阻塞报表查询
    return null
  }
}

function sharedBaseline(accountId) {
  const key = accountId || null
  if (baselineCache.pending && baselineCache.accountId === key) {
    return baselineCache.promise
  }
  baselineCache.accountId = key
  baselineCache.pending = true
  const request = fetchBaseline(accountId).finally(() => {
    if (baselineCache.promise === request) baselineCache.pending = false
  })
  baselineCache.promise = request
  return request
}

const currentMonthNumber = () => Number(currentMonth().split('-')[1])

/**
 * @param {number} [endOffset=0] 年份下拉向后延伸的年数
 * @param {object} [initial] 初始属期（如路由参数带来的年月），越界值读取时即被收紧
 * @param {number} [initial.year]
 * @param {number} [initial.quarter]
 * @param {number} [initial.month]
 */
export function useReportYears(endOffset = 0, initial = {}) {
  const accountStore = useAccountStore()
  const baseline = ref(null)
  const rawYear = ref(initial.year ?? currentYear())
  const rawQuarter = ref(initial.quarter ?? currentQuarter())
  const rawMonth = ref(initial.month ?? currentMonthNumber())

  let pending = Promise.resolve()
  let loadVersion = 0
  const load = () => {
    const accountId = accountStore.currentAccountId
    const version = ++loadVersion
    baseline.value = null
    pending = sharedBaseline(accountId).then(value => {
      if (version === loadVersion && accountStore.currentAccountId === accountId) {
        baseline.value = value
      }
    })
    return pending
  }
  const stop = watch(() => accountStore.currentAccountId, load, { immediate: true })
  if (getCurrentScope()) onScopeDispose(stop)

  // 基线年之前的属期不存在；基线年内的下限是基线月，其余年份从 1 月起。
  const floorYear = () => (baseline.value ? baseline.value.year : currentYear())
  const firstMonthOf = (year) => (
    baseline.value && Number(year) === baseline.value.year ? baseline.value.month : 1
  )
  const firstQuarterOf = (year) => Math.ceil(firstMonthOf(year) / 3)

  const years = computed(() => generateYears(Math.min(0, floorYear() - currentYear()), endOffset))

  // 年份本身不收紧：路由参数可以把页面带到基线之前的年份（那条链路的 409 由后端裁决），
  // 本模块只保证「跟着年份走的下拉与取值」永远落在该年允许的范围内。
  const year = computed({
    get: () => Number(rawYear.value) || currentYear(),
    set: (value) => { rawYear.value = Number(value) || currentYear() },
  })
  const quarter = computed({
    // 上界与下界都归 utils/periodBounds 拥有：季度只能是 1–4，且不早于基线当季。
    // 少了上界时路由带来的 quarter=99 会一路进请求，后端按属期解析身份直接 409。
    get: () => clampQuarter(rawQuarter.value, firstQuarterOf(year.value)),
    set: (value) => { rawQuarter.value = clampQuarter(value, firstQuarterOf(year.value)) },
  })
  const month = computed({
    get: () => clampMonth(rawMonth.value, firstMonthOf(year.value)),
    set: (value) => { rawMonth.value = clampMonth(value, firstMonthOf(year.value)) },
  })

  const quarters = computed(() => {
    const start = firstQuarterOf(year.value)
    return Array.from({ length: 5 - start }, (_, index) => start + index)
  })
  const months = computed(() => {
    const start = firstMonthOf(year.value)
    return Array.from({ length: 13 - start }, (_, index) => start + index)
  })

  const reset = () => {
    rawYear.value = currentYear()
    rawQuarter.value = currentQuarter()
    rawMonth.value = currentMonthNumber()
  }

  return {
    years, year, quarter, month, quarters, months,
    ready: () => pending,
    reset,
  }
}
