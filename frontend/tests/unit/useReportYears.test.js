/**
 * 缺陷 D-06 回归：报表年份下拉下限必须取账本身份基线年。
 *
 * 修复前固定 generateYears(-2,2) / (-3,0)，新建账本一选早于基线的年份就必然 409。
 * 后端拒绝猜测历史身份的行为不变，这里只锁前端不再提供必然失败的可选项。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { useAccountStore } from '../../src/stores/account'
import { useReportYears } from '../../src/composables/useReportYears'
import { currentYear } from '../../src/utils/date'
import accountsApi from '../../src/api/accounts'

vi.mock('../../src/api/accounts', () => ({
  default: { getTaxpayerIdentities: vi.fn() }
}))

describe('useReportYears（D-06）', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    useAccountStore().setCurrentAccount('1')
    vi.clearAllMocks()
  })

  it('基线在当年：下拉不早于当年', async () => {
    accountsApi.getTaxpayerIdentities.mockResolvedValue([
      { id: 1, effective_date: `${currentYear()}-03-01`, superseded_by_id: null }
    ])
    const { years, loadYears } = useReportYears(0)
    await loadYears()
    expect(years.value[0]).toBe(currentYear())
    expect(years.value).toEqual([currentYear()])
  })

  it('基线早于当年：下限下移到基线年，忽略已被取代的旧记录', async () => {
    accountsApi.getTaxpayerIdentities.mockResolvedValue([
      { id: 2, effective_date: `${currentYear() - 2}-12-01`, superseded_by_id: null },
      { id: 3, effective_date: `${currentYear() - 5}-01-01`, superseded_by_id: 9 }
    ])
    const { years, loadYears } = useReportYears(1)
    await loadYears()
    expect(years.value[0]).toBe(currentYear() - 2)
    expect(years.value.at(-1)).toBe(currentYear() + 1)
  })

  it('基线接口失败：退回当年，不提供必失败选项', async () => {
    accountsApi.getTaxpayerIdentities.mockRejectedValue(new Error('boom'))
    const { years, loadYears, monthsOf, quartersOf } = useReportYears(0)
    await loadYears()
    expect(years.value).toEqual([currentYear()])
    expect(monthsOf(currentYear())).toEqual([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12])
    expect(quartersOf(currentYear())).toEqual([1, 2, 3, 4])
  })

  it('SS-D06：基线当年的月份从基线月起，季度取包含基线月的季度', async () => {
    const baselineYear = currentYear() - 1
    accountsApi.getTaxpayerIdentities.mockResolvedValue([
      { id: 1, effective_date: `${baselineYear}-12-01`, superseded_by_id: null },
    ])
    const { loadYears, monthsOf, quartersOf, clampMonth, clampQuarter } = useReportYears(0)
    await loadYears()

    // 2025-11 早于基线 2025-12-01，不得出现在可选月份里
    expect(monthsOf(baselineYear)).toEqual([12])
    expect(quartersOf(baselineYear)).toEqual([4])
    expect(clampMonth(baselineYear, 11)).toBe(12)
    expect(clampQuarter(baselineYear, 1)).toBe(4)

    // 基线之后的年份不受影响
    expect(monthsOf(currentYear())).toEqual([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12])
    expect(quartersOf(currentYear())).toEqual([1, 2, 3, 4])
  })

  it('SS-D06：基线在当年 3 月时，当年 1-2 月与第一季度前段不提供', async () => {
    accountsApi.getTaxpayerIdentities.mockResolvedValue([
      { id: 1, effective_date: `${currentYear()}-03-15`, superseded_by_id: null },
    ])
    const { loadYears, monthsOf, quartersOf, clampMonth, clampQuarter } = useReportYears(0)
    await loadYears()

    expect(monthsOf(currentYear())[0]).toBe(3)
    expect(quartersOf(currentYear())).toEqual([1, 2, 3, 4])
    expect(clampMonth(currentYear(), 1)).toBe(3)
    expect(clampQuarter(currentYear(), 1)).toBe(1)
  })
})
