import { defineStore } from 'pinia'
import { ElMessage } from 'element-plus'
import commonApi from '../api/common'
import { useAccountStore } from './account'
import { decodeEnumsEnvelope, decodeEnumDomain, toReadError } from '../composables/readResource'

/**
 * 系统选项（枚举）唯一入口
 *
 * 值集与标签都来自 /api/enums（真相源 backend/enums.py），前端不抄第二份清单。
 * 信封形状与标签键集漂移交给 readResource.decodeEnumsEnvelope；具体域缺失、
 * 值集为空由 decodeEnumDomain 显式报错，不静默返回空数组冒充「没有选项」。
 *
 * status 与取数资源同一套语义：loading / error / success。
 * 页面只按状态决定显示，不再自己 `enums?.values?.x || []` 造选项。
 */

export const ENUMS_LOADING = 'loading'
export const ENUMS_ERROR = 'error'
export const ENUMS_SUCCESS = 'success'

/** 值集 + 标签表 → 选项；标签缺失回落原值，不丢选项 */
function optionsOf(state, type) {
  const values = state.enums?.values?.[type]
  if (!Array.isArray(values)) return []
  const labels = state.enums.labels?.[type] || {}
  return values.map(value => ({ label: labels[value] ?? value, value }))
}

/** 中文列表型枚举（值即文案）：label=value */
function plainOptionsOf(state, type) {
  const values = state.enums?.values?.[type]
  if (!Array.isArray(values)) return []
  return values.map(value => ({ label: value, value }))
}

export const useEnumsStore = defineStore('enums', {
  state: () => ({
    enums: null,  // { values: {...}, labels: {...} }；未加载或解码失败时为 null
    status: ENUMS_LOADING,
    error: null,
    loadedAccountId: '',  // 记录当前枚举对应的账本ID
    fetchGeneration: 0
  }),

  getters: {
    loaded: (state) => state.status === ENUMS_SUCCESS && state.enums !== null,
    isError: (state) => state.status === ENUMS_ERROR,
    errorMessage: (state) => state.error?.message || '',

    // 获取某枚举类型的原始值（数组，或「分组 → 数组」的字典）；域不存在返回空数组。
    // 分组型域（如 intake_settlement_by_business_kind）由调用方按分组键再取一次，
    // 这里不做扁平化——扁平化会把「哪个分组允许哪些值」这条业务规则丢掉。
    getValues: (state) => (type) => {
      const value = state.enums?.values?.[type]
      if (value === undefined || value === null) return []
      return value
    },

    // 获取某枚举类型某值的中文标签；缺标签回落原值（不丢选项、不显示空白）
    getLabel: (state) => (type, value) => {
      if (!state.enums) return value
      return state.enums.labels?.[type]?.[value] || value
    },

    // ── 选项数组（{label, value} 格式，供 el-select 使用）──

    // 订单状态选项
    orderStatusOptions(state) { return optionsOf(state, 'order_status') },

    // 支付状态选项
    paymentStatusOptions(state) { return optionsOf(state, 'payment_status') },
    noInvoiceSaleInitialPaymentStatusOptions(state) { return optionsOf(state, 'no_invoice_sale_initial_payment_statuses') },

    // 支付方式选项
    paymentMethodOptions(state) { return optionsOf(state, 'payment_method') },

    // 发票方向选项
    invoiceDirectionOptions(state) { return optionsOf(state, 'invoice_direction') },

    // 采购用途选项（#314）：值集唯一出处 backend/enums.PurchasePurpose，经 /api/enums 下发
    purchasePurposeOptions(state) { return optionsOf(state, 'purchase_purpose') },

    // 发票类型选项
    invoiceTypeOptions(state) { return optionsOf(state, 'invoice_type') },

    // 认证状态选项
    certificationStatusOptions(state) { return optionsOf(state, 'certification_status') },

    // 发票状态选项
    invoiceStatusOptions(state) { return optionsOf(state, 'invoice_status') },

    // 费用类别选项（中文列表，label=value）
    expenseCategoryOptions(state) { return plainOptionsOf(state, 'expense_categories') },

    // 固定资产类别选项（中文列表，label=value；与无形资产各自独立清单，#191）
    assetCategoryOptions(state) { return plainOptionsOf(state, 'asset_categories') },

    // 无形资产类别选项
    intangibleAssetCategoryOptions(state) { return plainOptionsOf(state, 'intangible_asset_categories') },

    // 费用功能分类选项（中文列表，label=value）
    expenseFunctionCategoryOptions(state) { return plainOptionsOf(state, 'expense_functional_categories') },

    // 个人支出类别选项
    personalExpenseCategoryOptions(state) { return plainOptionsOf(state, 'personal_expense_categories') },

    // 个人收入类别选项
    personalIncomeCategoryOptions(state) { return plainOptionsOf(state, 'personal_income_categories') },

    // 现金流类别选项
    flowCategoryOptions(state) { return optionsOf(state, 'flow_category') },

    // 现金流水的对方科目选项（分类按它派生；后端必填，前端同源）
    cashFlowCounterAccountOptions(state) { return plainOptionsOf(state, 'cash_flow_counter_accounts') },

    // 项目状态选项（项目成本页筛选下拉）
    projectStatusOptions(state) { return optionsOf(state, 'project_status') },

    // 账本业务主体类型选项（新建账本弹窗）
    accountKindOptions(state) { return optionsOf(state, 'account_kind') },

    // 经营所得征收方式选项（个体工商户）
    incomeTaxMethodOptions(state) { return optionsOf(state, 'income_tax_method') },

    // 增值税申报周期选项（个体工商户）
    vatFilingCycleOptions(state) { return optionsOf(state, 'vat_filing_cycle') },

    // 证据录入方式选项（人工事实与银行余额依据共用）：值集唯一出处 enums.EvidenceSourceType
    evidenceSourceTypeOptions(state) { return optionsOf(state, 'evidence_source_type') },

    // 缴款/申报税种选项（#374）：值集与标签唯一出处 enums.PaymentTaxType；
    // 与知识规则税种域（knowledge_tax_type）是两个维度，不合并。
    // 加载中/失败由页面显示状态；成功信封缺域或空域必须显式报错。
    paymentTaxTypeOptions(state) {
      if (state.status !== ENUMS_SUCCESS) return []
      return decodeEnumDomain(state.enums, 'payment_tax_type').options
    },

    // 知识规则目标类型分组（#383）：值与标签均随 /api/enums 下发
    knowledgeTargetTypeOptions(state) { return optionsOf(state, 'knowledge_target_type') }
  },

  actions: {
    /**
     * 读某个枚举域的选项。域缺失或值集为空时抛错（DecodeError），
     * 由调用方决定展示失败还是禁用下拉——不返回空数组冒充「没有可选项」。
     */
    domainOptions(type) {
      return decodeEnumDomain(this.enums, type).options
    },

    async fetchEnums(force = false) {
      const accountStore = useAccountStore()
      const currentId = accountStore.currentAccountId
      if (!force && this.status === ENUMS_SUCCESS && this.loadedAccountId === currentId) return
      const requestGeneration = ++this.fetchGeneration
      this.status = ENUMS_LOADING
      this.error = null
      try {
        const data = await commonApi.getEnums()
        if (requestGeneration !== this.fetchGeneration || accountStore.currentAccountId !== currentId) return
        // 结构解码：缺 values、域不是数组/字典、标签键集漂移都落错误
        this.enums = decodeEnumsEnvelope(data)
        this.status = ENUMS_SUCCESS
        this.loadedAccountId = currentId
      } catch (e) {
        if (requestGeneration !== this.fetchGeneration || accountStore.currentAccountId !== currentId) return
        this.enums = null
        this.error = toReadError(e, '系统选项')
        this.status = ENUMS_ERROR
        ElMessage.warning(`系统选项加载失败：${this.error.message}`)
      }
    },

    // 强制刷新（用于账本切换后调用）
    async refreshEnums() {
      await this.fetchEnums(true)
    }
  }
})
