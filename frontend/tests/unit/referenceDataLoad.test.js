import { createLedgerPinia } from '../support/ledger-pinia'
import { describe, expect, it, vi, beforeEach } from 'vitest'
import { setActivePinia } from 'pinia'
import { ElMessage } from 'element-plus'

vi.mock('../../src/api/bankAccounts', () => ({
  default: { getBankAccounts: vi.fn() },
}))
vi.mock('../../src/api/products', () => ({
  default: { getProducts: vi.fn() },
}))
vi.mock('../../src/api/common', () => ({
  default: { getEnums: vi.fn() },
}))

import bankAccountsApi from '../../src/api/bankAccounts'
import productsApi from '../../src/api/products'
import commonApi from '../../src/api/common'
import { useBankAccounts } from '../../src/composables/useBankAccounts'
import { useOrderPage } from '../../src/composables/useOrderPage'

const CANCEL = { code: 'ERR_CANCELED', name: 'CanceledError', message: 'canceled', config: {} }

describe('引用数据加载失败提示（#433 同类）', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('银行账户：请求取消时静默降级为空列表', async () => {
    bankAccountsApi.getBankAccounts.mockRejectedValue(CANCEL)
    const errorSpy = vi.spyOn(ElMessage, 'error').mockImplementation(() => {})
    const warningSpy = vi.spyOn(ElMessage, 'warning').mockImplementation(() => {})
    const { bankAccounts, loadBankAccounts } = useBankAccounts()
    await loadBankAccounts()
    expect(bankAccounts.value).toEqual([])
    expect(errorSpy).not.toHaveBeenCalled()
    expect(warningSpy).not.toHaveBeenCalled()
    errorSpy.mockRestore()
    warningSpy.mockRestore()
  })

  it('银行账户：真实失败经统一错误处理提示一次', async () => {
    bankAccountsApi.getBankAccounts.mockRejectedValue({ config: { url: '/api/bank-accounts' }, message: 'Network Error' })
    const errorSpy = vi.spyOn(ElMessage, 'error').mockImplementation(() => {})
    const { bankAccounts, loadBankAccounts } = useBankAccounts()
    await loadBankAccounts()
    expect(bankAccounts.value).toEqual([])
    expect(errorSpy).toHaveBeenCalledTimes(1)
    expect(errorSpy).toHaveBeenCalledWith('网络连接失败，请检查网络')
    errorSpy.mockRestore()
  })

  it('订单页下拉：产品/伙伴请求取消时不提示失败', async () => {
    setActivePinia(createLedgerPinia())
    commonApi.getEnums.mockResolvedValue({ values: {}, labels: {} })
    const ordersApi = { getList: vi.fn().mockResolvedValue({ items: [], total: 0 }) }
    productsApi.getProducts.mockRejectedValue(CANCEL)
    const partnersApi = { getCustomers: vi.fn().mockResolvedValue({ items: [] }) }
    const errorSpy = vi.spyOn(ElMessage, 'error').mockImplementation(() => {})
    const warningSpy = vi.spyOn(ElMessage, 'warning').mockImplementation(() => {})
    const page = useOrderPage({ orderType: 'sale', api: ordersApi, exportType: 'sales', autoFillPrice: false })
    await page.loadOptions(partnersApi.getCustomers)
    expect(errorSpy).not.toHaveBeenCalled()
    expect(warningSpy).not.toHaveBeenCalled()
    expect(page.products.value).toEqual([])
    errorSpy.mockRestore()
    warningSpy.mockRestore()
  })
})
