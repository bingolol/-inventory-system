import { defineStore } from 'pinia'
import { ElMessage } from 'element-plus'
import commonApi from '../api/common'
import { useAccountStore } from './account'

export const useEnumsStore = defineStore('enums', {
  state: () => ({
    enums: null,  // { values: {...}, labels: {...} }
    loaded: false,
    error: false,
    loadedAccountId: ''  // 记录当前枚举对应的账本ID
  }),

  getters: {
    // 获取某枚举类型的所有值（数组）
    getValues: (state) => (type) => {
      if (!state.enums) return []
      return state.enums.values[type] || []
    },

    // 获取某枚举类型某值的中文标签
    getLabel: (state) => (type, value) => {
      if (!state.enums) return value
      return state.enums.labels[type]?.[value] || value
    },

    // ── 选项数组（{label, value} 格式，供 el-select 使用）──

    // 订单状态选项
    orderStatusOptions(state) {
      if (!state.enums) return []
      const values = state.enums.values.order_status || []
      const labels = state.enums.labels.order_status || {}
      return values.map(v => ({ label: labels[v] || v, value: v }))
    },

    // 支付状态选项
    paymentStatusOptions(state) {
      if (!state.enums) return []
      const values = state.enums.values.payment_status || []
      const labels = state.enums.labels.payment_status || {}
      return values.map(v => ({ label: labels[v] || v, value: v }))
    },

    // 支付方式选项
    paymentMethodOptions(state) {
      if (!state.enums) return []
      const values = state.enums.values.payment_method || []
      const labels = state.enums.labels.payment_method || {}
      return values.map(v => ({ label: labels[v] || v, value: v }))
    },

    // 发票方向选项
    invoiceDirectionOptions(state) {
      if (!state.enums) return []
      const values = state.enums.values.invoice_direction || []
      const labels = state.enums.labels.invoice_direction || {}
      return values.map(v => ({ label: labels[v] || v, value: v }))
    },

    // 采购用途选项（#314）：值集唯一出处 backend/enums.PurchasePurpose，经 /api/enums 下发
    purchasePurposeOptions(state) {
      if (!state.enums) return []
      const values = state.enums.values.purchase_purpose || []
      const labels = state.enums.labels.purchase_purpose || {}
      return values.map(v => ({ label: labels[v] || v, value: v }))
    },

    // 发票类型选项
    invoiceTypeOptions(state) {
      if (!state.enums) return []
      const values = state.enums.values.invoice_type || []
      const labels = state.enums.labels.invoice_type || {}
      return values.map(v => ({ label: labels[v] || v, value: v }))
    },

    // 认证状态选项
    certificationStatusOptions(state) {
      if (!state.enums) return []
      const values = state.enums.values.certification_status || []
      const labels = state.enums.labels.certification_status || {}
      return values.map(v => ({ label: labels[v] || v, value: v }))
    },

    // 发票状态选项
    invoiceStatusOptions(state) {
      if (!state.enums) return []
      const values = state.enums.values.invoice_status || []
      const labels = state.enums.labels.invoice_status || {}
      return values.map(v => ({ label: labels[v] || v, value: v }))
    },

    // 费用类别选项（中文列表，label=value）
    expenseCategoryOptions(state) {
      if (!state.enums) return []
      const values = state.enums.values.expense_categories || []
      return values.map(v => ({ label: v, value: v }))
    },

    // 固定资产类别选项（中文列表，label=value；与无形资产各自独立清单，#191）
    assetCategoryOptions(state) {
      if (!state.enums) return []
      const values = state.enums.values.asset_categories || []
      return values.map(v => ({ label: v, value: v }))
    },

    // 无形资产类别选项
    intangibleAssetCategoryOptions(state) {
      if (!state.enums) return []
      const values = state.enums.values.intangible_asset_categories || []
      return values.map(v => ({ label: v, value: v }))
    },

    // 费用功能分类选项（中文列表，label=value）
    expenseFunctionCategoryOptions(state) {
      if (!state.enums) return []
      const values = state.enums.values.expense_functional_categories || []
      return values.map(v => ({ label: v, value: v }))
    },

    // 个人支出类别选项
    personalExpenseCategoryOptions(state) {
      if (!state.enums) return []
      const values = state.enums.values.personal_expense_categories || []
      return values.map(v => ({ label: v, value: v }))
    },

    // 个人收入类别选项
    personalIncomeCategoryOptions(state) {
      if (!state.enums) return []
      const values = state.enums.values.personal_income_categories || []
      return values.map(v => ({ label: v, value: v }))
    },

    // 现金流类别选项
    flowCategoryOptions(state) {
      if (!state.enums) return []
      const values = state.enums.values.flow_category || []
      const labels = state.enums.labels.flow_category || {}
      return values.map(v => ({ label: labels[v] || v, value: v }))
    },

    // 现金流水的对方科目选项（分类按它派生；后端必填，前端同源）
    cashFlowCounterAccountOptions(state) {
      if (!state.enums) return []
      const values = state.enums.values.cash_flow_counter_accounts || []
      return values.map(v => ({ label: v, value: v }))
    },

    // 项目状态选项（项目成本页筛选下拉）
    projectStatusOptions(state) {
      if (!state.enums) return []
      const values = state.enums.values.project_status || []
      const labels = state.enums.labels.project_status || {}
      return values.map(v => ({ label: labels[v] || v, value: v }))
    },

    // 账本业务主体类型选项（新建账本弹窗）
    accountKindOptions(state) {
      if (!state.enums) return []
      const values = state.enums.values.account_kind || []
      const labels = state.enums.labels.account_kind || {}
      return values.map(v => ({ label: labels[v] || v, value: v }))
    },

    // 经营所得征收方式选项（个体工商户）
    incomeTaxMethodOptions(state) {
      if (!state.enums) return []
      const values = state.enums.values.income_tax_method || []
      const labels = state.enums.labels.income_tax_method || {}
      return values.map(v => ({ label: labels[v] || v, value: v }))
    },

    // 增值税申报周期选项（个体工商户）
    vatFilingCycleOptions(state) {
      if (!state.enums) return []
      const values = state.enums.values.vat_filing_cycle || []
      const labels = state.enums.labels.vat_filing_cycle || {}
      return values.map(v => ({ label: labels[v] || v, value: v }))
    },

    // 证据录入方式选项（人工事实与银行余额依据共用）：值集唯一出处 enums.EvidenceSourceType
    evidenceSourceTypeOptions(state) {
      if (!state.enums) return []
      const values = state.enums.values.evidence_source_type || []
      const labels = state.enums.labels.evidence_source_type || {}
      return values.map(v => ({ label: labels[v] || v, value: v }))
    }
  },

  actions: {
    async fetchEnums(force = false) {
      const accountStore = useAccountStore()
      const currentId = accountStore.currentAccountId
      if (!force && this.loaded && this.loadedAccountId === currentId) return
      try {
        const data = await commonApi.getEnums()
        // 防止竞态：请求返回时账本已切换，则忽略此响应
        if (accountStore.currentAccountId !== currentId) return
        this.enums = data
        this.loaded = true
        this.loadedAccountId = currentId
      } catch (e) {
        this.error = true
        ElMessage.warning('系统选项加载失败，请刷新页面重试')
      }
    },

    // 强制刷新（用于账本切换后调用）
    async refreshEnums() {
      await this.fetchEnums(true)
    }
  }
})