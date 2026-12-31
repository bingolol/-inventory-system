import { createLedgerPinia } from '../support/ledger-pinia'
/**
 * 缺陷 D-06 / SS-D06 回归：报表属期选择器
 *
 * 后端按业务日期解析纳税人身份，早于账本身份基线的属期一律 409；
 * 本模块的不变量是「读到的属期永远合法」——越界值在读取时就被收进基线范围，
 * 调用方不需要记得在任何时刻手动收紧。
 *
 * 修复前是 6 个纯函数 + 「记得在发请求前 clamp」的口头约定，17 处调用散在 3 个页面；
 * 这里锁的是不变量本身：写入越界值、基线迟到、换年、重置、换账本。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { setActivePinia } from 'pinia'
import { nextTick } from 'vue'
import { useAccountStore } from '../../src/stores/account'
import { useReportYears } from '../../src/composables/useReportYears'
import { currentYear, currentQuarter, currentMonth } from '../../src/utils/date'
import accountsApi from '../../src/api/accounts'

vi.mock('../../src/api/accounts', () => ({
  default: { getTaxpayerIdentities: vi.fn() }
}))

const baselineIn = (date) => [{ id: 1, effective_date: date, superseded_by_id: null }]
const currentMonthNumber = () => Number(currentMonth().split('-')[1])

describe('useReportYears 属期选择器（D-06 / SS-D06）', () => {
  beforeEach(() => {
    setActivePinia(createLedgerPinia())
    useAccountStore().setCurrentAccount('1')
    vi.clearAllMocks()
  })

  it('基线在当年：年份下拉不早于当年', async () => {
    accountsApi.getTaxpayerIdentities.mockResolvedValue(baselineIn(`${currentYear()}-03-01`))
    const { years, ready } = useReportYears(0)
    await ready()
    expect(years.value).toEqual([currentYear()])
  })

  it('基线早于当年：下限下移到基线年，忽略已被取代的旧记录', async () => {
    accountsApi.getTaxpayerIdentities.mockResolvedValue([
      { id: 2, effective_date: `${currentYear() - 2}-12-01`, superseded_by_id: null },
      { id: 3, effective_date: `${currentYear() - 5}-01-01`, superseded_by_id: 9 }
    ])
    const { years, ready } = useReportYears(1)
    await ready()
    expect(years.value[0]).toBe(currentYear() - 2)
    expect(years.value.at(-1)).toBe(currentYear() + 1)
  })

  it('基线接口失败：退回当年，不提供必失败选项', async () => {
    accountsApi.getTaxpayerIdentities.mockRejectedValue(new Error('boom'))
    const { years, months, quarters, ready } = useReportYears(0)
    await ready()
    expect(years.value).toEqual([currentYear()])
    expect(months.value).toEqual([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12])
    expect(quarters.value).toEqual([1, 2, 3, 4])
  })

  it('SS-D06：基线当年的月份从基线月起，季度取包含基线月的季度', async () => {
    const baselineYear = currentYear() - 1
    accountsApi.getTaxpayerIdentities.mockResolvedValue(baselineIn(`${baselineYear}-12-01`))
    const { year, months, quarters, ready } = useReportYears(0)
    await ready()

    // 2025-11 早于基线 2025-12-01，不得出现在可选月份里
    year.value = baselineYear
    expect(months.value).toEqual([12])
    expect(quarters.value).toEqual([4])

    // 基线之后的年份不受影响
    year.value = currentYear()
    expect(months.value).toEqual([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12])
    expect(quarters.value).toEqual([1, 2, 3, 4])
  })

  it('SS-D06：基线在当年 3 月时，当年 1-2 月不提供，季度下限为 1', async () => {
    accountsApi.getTaxpayerIdentities.mockResolvedValue(baselineIn(`${currentYear()}-03-15`))
    const { year, quarter, months, quarters, ready } = useReportYears(0)
    await ready()
    year.value = currentYear()

    expect(months.value[0]).toBe(3)
    expect(quarters.value).toEqual([1, 2, 3, 4])
    quarter.value = 1
    expect(quarter.value).toBe(1)
  })

  it('写入越界的月份与季度：读回时被收进基线范围', async () => {
    const baselineYear = currentYear() - 1
    accountsApi.getTaxpayerIdentities.mockResolvedValue(baselineIn(`${baselineYear}-12-01`))
    const { year, month, quarter, ready } = useReportYears(0)
    await ready()

    year.value = baselineYear
    month.value = 11
    quarter.value = 1
    expect(month.value).toBe(12)
    expect(quarter.value).toBe(4)
  })

  it('基线迟到期间取值不越界（时序封在模块内）', async () => {
    let release
    accountsApi.getTaxpayerIdentities.mockReturnValue(new Promise(resolve => { release = resolve }))
    const { year, quarter, month, months, quarters, years, ready } = useReportYears(0)

    // 基线还没回来：下限是当年 1 月，不提供必失败的属期
    expect(year.value).toBe(currentYear())
    expect(years.value).toEqual([currentYear()])
    expect(months.value[0]).toBe(1)
    expect(quarters.value[0]).toBe(1)

    release(baselineIn(`${currentYear()}-03-01`))
    await ready()

    // 基线落地后同一份取值自动收紧，调用方没有再做任何动作
    expect(months.value[0]).toBe(3)
    expect(month.value).toBeGreaterThanOrEqual(3)
    expect(quarter.value).toBeGreaterThanOrEqual(1)
  })

  it('换年：季度随年份自动收紧，不需要调用方再调一次', async () => {
    const baselineYear = currentYear() - 1
    accountsApi.getTaxpayerIdentities.mockResolvedValue(baselineIn(`${baselineYear}-12-01`))
    const { year, quarter, ready } = useReportYears(0)
    await ready()

    year.value = baselineYear
    expect(quarter.value).toBe(4)

    year.value = currentYear()
    expect(quarter.value).toBeGreaterThanOrEqual(1)
  })

  it('reset：回到当前年月季并仍受基线约束', async () => {
    accountsApi.getTaxpayerIdentities.mockResolvedValue(baselineIn(`${currentYear()}-03-01`))
    const { year, month, quarter, reset, ready } = useReportYears(0)
    await ready()

    year.value = currentYear()
    month.value = 1
    quarter.value = 1
    reset()
    expect(year.value).toBe(currentYear())
    expect(month.value).toBe(Math.max(currentMonthNumber(), 3))
    expect(quarter.value).toBe(currentQuarter())
  })

  it('初始属期早于基线：下拉收紧到该年允许的起点，年份本身保留（路由带入的历史属期由后端裁决）', async () => {
    const baselineYear = currentYear() - 1
    accountsApi.getTaxpayerIdentities.mockResolvedValue(baselineIn(`${baselineYear}-12-01`))
    const { year, month, quarters, ready } = useReportYears(0, { year: baselineYear, month: 1 })
    await ready()
    expect(year.value).toBe(baselineYear)
    expect(month.value).toBe(12)
    expect(quarters.value).toEqual([4])
  })

  it('同一页面的两个属期共用一次基线请求', async () => {
    accountsApi.getTaxpayerIdentities.mockResolvedValue(baselineIn(`${currentYear()}-03-01`))
    const first = useReportYears(2)
    const second = useReportYears(2)
    await Promise.all([first.ready(), second.ready()])
    expect(accountsApi.getTaxpayerIdentities).toHaveBeenCalledTimes(1)
  })

  it('换账本：重新取基线并收紧取值', async () => {
    const baselineYear = currentYear() - 2
    accountsApi.getTaxpayerIdentities.mockResolvedValue(baselineIn(`${baselineYear}-06-01`))
    const { year, years, ready } = useReportYears(0)
    await ready()
    expect(years.value[0]).toBe(baselineYear)

    useAccountStore().setCurrentAccount('2')
    await nextTick()
    await ready()
    expect(accountsApi.getTaxpayerIdentities).toHaveBeenCalledTimes(2)
    expect(years.value[0]).toBe(baselineYear)
    expect(year.value).toBe(currentYear())
  })

  it('旧账本迟到的基线不得覆盖新账本', async () => {
    let resolveOld
    const oldRequest = new Promise(resolve => { resolveOld = resolve })
    accountsApi.getTaxpayerIdentities.mockImplementation(accountId => (
      accountId === '1'
        ? oldRequest
        : Promise.resolve(baselineIn(`${currentYear() - 2}-06-01`))
    ))
    const { months, ready } = useReportYears(0)
    const firstReady = ready()
    await Promise.resolve()

    useAccountStore().setCurrentAccount('2')
    await nextTick()
    await ready()
    expect(months.value[0]).toBe(1)

    resolveOld(baselineIn(`${currentYear()}-03-01`))
    await firstReady
    expect(months.value[0]).toBe(1)
  })
})

describe('#369 季度读取必须有 1–4 上界', () => {
  beforeEach(() => {
    setActivePinia(createLedgerPinia())
    useAccountStore().setCurrentAccount('1')
    vi.clearAllMocks()
    accountsApi.getTaxpayerIdentities.mockResolvedValue(baselineIn(`${currentYear()}-01-01`))
  })

  it('初始 quarter=99 被收进 1–4，不会一路带到请求里', async () => {
    const { quarter, ready } = useReportYears(0, { quarter: 99 })
    await ready()
    expect(quarter.value).toBe(4)
    expect(quarter.value).toBeLessThanOrEqual(4)
  })

  it('写入越界季度（99 / 0 / 负数）读回都在 1–4 内', async () => {
    const { quarter, ready } = useReportYears(0)
    await ready()
    for (const value of [99, 0, -3]) {
      quarter.value = value
      expect(quarter.value).toBeGreaterThanOrEqual(1)
      expect(quarter.value).toBeLessThanOrEqual(4)
    }
  })

  it('非数字季度回落到基线当季，不产生 NaN', async () => {
    const { quarter, ready } = useReportYears(0, { quarter: 'abc' })
    await ready()
    expect(quarter.value).toBe(1)
  })

  it('基线年在第 4 季度：下界与上界同时生效（只能选第 4 季度）', async () => {
    accountsApi.getTaxpayerIdentities.mockResolvedValue(baselineIn(`${currentYear()}-11-01`))
    const { year, quarter, quarters, ready } = useReportYears(0)
    await ready()
    year.value = currentYear()
    expect(quarters.value).toEqual([4])
    quarter.value = 1
    expect(quarter.value).toBe(4)
    quarter.value = 99
    expect(quarter.value).toBe(4)
  })

  it('月份既有行为不变：上界 12、下界基线月', async () => {
    const { month, ready } = useReportYears(0, { month: 99 })
    await ready()
    expect(month.value).toBe(12)
    month.value = 0
    expect(month.value).toBe(1)
  })

  it('年份本身仍不收紧（历史属期由后端裁决）', async () => {
    const { year, ready } = useReportYears(0, { year: currentYear() - 5 })
    await ready()
    expect(year.value).toBe(currentYear() - 5)
  })
})
