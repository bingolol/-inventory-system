import { ref, computed } from 'vue'
import { saleEditFields, saleLineCents } from '../utils/saleEdit'
import { ElMessage } from 'element-plus'
import { handleError } from '../utils/errorHandler'
import { priceFieldFor } from '../constants/terminology'

/**
 * 订单表单 composable
 *
 * 封装采购/销售单的明细行管理、防重检查、合计计算等通用表单逻辑。
 * 从 Sales.vue / Purchases.vue 提取，通过配置区分订单类型。
 *
 * @param {Object} config
 * @param {string} config.orderType - 'sale' | 'purchase'
 * @param {Object} config.api - 订单API对象 { create, update, delete, getList }
 * @param {Function} config.onSuccess - 操作成功后的回调（如刷新列表）
 * @param {boolean} [config.autoFillPrice=false] - 选择商品时是否自动填充单价（采购=进价，销售=售价）
 * @param {import('vue').Ref<Array>} [config.products] - 外部共享的商品列表 ref；
 *   不传时自建空列表（此时自动带价将静默失效——下拉与带价必须同源）
 */
export function useOrderForm(config) {
  const { orderType, api, onSuccess, autoFillPrice = false, products: sharedProducts } = config

  // ── 操作反馈 ──
  const operationFeedback = ref({
    show: false,
    type: 'success', // 'success' | 'warning' | 'info'
    message: '',
    details: [] // [{ label: '库存变化', value: '-5' }, ...]
  })

  const clearFeedback = () => {
    operationFeedback.value.show = false
    operationFeedback.value.details = []
  }

  // ── 新建表单 ──
  const dialogVisible = ref(false)
  const form = ref({
    id: null,
    items: [{ product_id: null, quantity: 1, unit_price: 0 }]
  })
  // 与 useOrderPage 共享同一份商品列表；自建空 ref 曾导致自动带价永远 find 不到商品
  const products = sharedProducts ?? ref([])

  const orderTotal = computed(() =>
    form.value.items.reduce((sum, item) => sum + (item.quantity * item.unit_price), 0)
  )

  // ── 编辑表单 ──
  const editDialogVisible = ref(false)
  const editingId = ref(null)
  const editForm = ref({
    id: null,
    items: []
  })

  const editOrderTotal = computed(() => {
    if (orderType === 'sale') {
      const cents = editForm.value.items.map(saleLineCents)
      if (!cents.length || cents.includes(null)) return null
      return cents.reduce((sum, amount) => sum + amount, 0) / 100
    }
    return editForm.value.items.reduce((sum, item) => sum + (item.quantity * item.unit_price), 0)
  })

  // ── 明细行操作工厂 ──
  const createItemActions = (formRef) => {
    const addItem = () => {
      formRef.value.items.push({ product_id: null, quantity: 1, unit_price: 0 })
    }
    const removeItem = (idx) => {
      formRef.value.items.splice(idx, 1)
    }
    const onItemProductChange = (idx) => {
      const currentProductId = formRef.value.items[idx].product_id
      if (!currentProductId) return

      // 自动填充单价（销售取售价、采购取采购价）；API 返回 Decimal 字符串，Number 化后再入模
      if (formRef === editForm && orderType === 'sale') {
        formRef.value.items[idx].gross_unit_price = null
      } else if (autoFillPrice) {
        const p = products.value.find(x => x.id === currentProductId)
        if (p) formRef.value.items[idx].unit_price = Number(p[priceFieldFor(orderType)]) || 0
      }

      // 防重检查
      const dupIdx = formRef.value.items.findIndex((item, i) => i !== idx && item.product_id === currentProductId)
      if (dupIdx !== -1) {
        const prodName = products.value.find(p => p.id === currentProductId)?.name || `ID=${currentProductId}`
        ElMessage.warning(`商品"${prodName}"已在第${dupIdx + 1}行，请直接修改数量`)
        formRef.value.items[idx].product_id = null
      }
    }
    return { addItem, removeItem, onItemProductChange }
  }

  const { addItem, removeItem, onItemProductChange } = createItemActions(form)
  const { addItem: addEditItem, removeItem: removeEditItem, onItemProductChange: onEditItemProductChange } = createItemActions(editForm)

  // ── 状态变更 ──
  // payload 用于附带取消口径等字段（如 { cash_handling: 'refund' }），默认不传
  const changeStatus = async (id, status, payload = {}) => {
    try {
      await api.update(id, { status, ...payload })
      ElMessage.success('状态已更新')
      onSuccess?.()
    } catch (e) {
      handleError(e, { defaultMsg: '更新失败' })
    }
  }

  // ── 删除 ──
  const handleDelete = async (id) => {
    try {
      await api.delete(id)
      ElMessage.success('已删除')
      onSuccess?.()
    } catch (e) {
      handleError(e, { defaultMsg: '删除失败' })
    }
  }

  // ── 重置新建表单 ──
  const resetForm = (defaults = {}) => {
    form.value = {
      id: null,
      items: [{ product_id: null, quantity: 1, unit_price: 0 }],
      ...defaults
    }
  }

  // ── 设置编辑表单 ──
  const setEditForm = (row, defaults = {}) => {
    editingId.value = row.id
    if (orderType === 'sale') {
      editForm.value = { id: row.id, ...saleEditFields(row) }
      return
    }
    editForm.value = {
      id: row.id,
      items: (row.items || []).map(item => ({
        product_id: item.product_id,
        quantity: Number(item.quantity),
        unit_price: Number(item.unit_price),
        // P1-1：编辑只改数量/单价时后端沿用原行税率；这里保留原值，避免整行丢失
        tax_rate: item.tax_rate == null ? undefined : Number(item.tax_rate)
      })),
      ...defaults
    }
  }

  return {
    // 操作反馈
    operationFeedback,
    clearFeedback,
    // 新建表单
    dialogVisible,
    form,
    products,
    orderTotal,
    addItem,
    removeItem,
    onItemProductChange,
    resetForm,
    // 编辑表单
    editDialogVisible,
    editingId,
    editForm,
    editOrderTotal,
    addEditItem,
    removeEditItem,
    onEditItemProductChange,
    setEditForm,
    // 通用操作
    changeStatus,
    handleDelete
  }
}