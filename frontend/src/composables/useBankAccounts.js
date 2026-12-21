import { ref } from 'vue'
import bankAccountsApi from '../api/bankAccounts'
import { handleError } from '../utils/errorHandler'

/**
 * 银行账户下拉引用加载（统一入口）
 *
 * 供需要"银行账户下拉选项"的弹窗/筛选栏使用（付款、偿还、费用付款等）。
 * 加载失败统一提示一次并降级为空列表——此前各页静默/console/warning 三种表现不一致。
 * 银行账户主数据页（views/BankAccounts.vue）有自己的加载与默认选中逻辑，不使用本模块。
 *
 * @param {Object} [options]
 * @param {boolean} [options.silent=false] - 静默降级（不提示），仅当下拉完全可选时使用
 */
export function useBankAccounts(options = {}) {
  const { silent = false } = options
  const bankAccounts = ref([])

  async function loadBankAccounts() {
    try {
      const r = await bankAccountsApi.getBankAccounts()
      bankAccounts.value = r?.items || r || []
    } catch (e) {
      bankAccounts.value = []
      if (!silent) handleError(e, { defaultMsg: '银行账户列表加载失败，部分选项不可用' })
    }
  }

  return { bankAccounts, loadBankAccounts }
}
