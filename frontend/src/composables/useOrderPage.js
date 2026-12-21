import { ref, computed } from 'vue'
import productsApi from '../api/products'
import { handleError } from '../utils/errorHandler'
import { useList } from './useList'
import { useOrderForm } from './useOrderForm'
import { useAccountAwareData } from './useAccountAwareData'
import { useEnumsStore } from '../stores/enums'

export function useOrderPage(config) {
  const { orderType, api, exportType, autoFillPrice } = config

  const enumsStore = useEnumsStore()

  const {
    list, loading, status, empty, filters, pagination,
    loadData, search, reset, exportData, getSummaries
  } = useList({
    api: { getList: api.getList },
    method: 'getList',
    exportType,
    summaryColumn: 'total_price',
    defaultFilters: { keyword: '', dateRange: null, status: '' },
    buildParams: (f) => {
      const params = {}
      if (f.keyword) params.keyword = f.keyword
      if (f.dateRange) {
        params.start_date = f.dateRange[0]
        params.end_date = f.dateRange[1]
      }
      if (f.status) params.status = f.status
      return params
    }
  })

  // 模板沿用 keyword / dateRange / statusFilter 三个独立绑定，底层统一挂在 filters 上
  const keyword = computed({
    get: () => filters.value.keyword,
    set: (v) => { filters.value.keyword = v }
  })
  const dateRange = computed({
    get: () => filters.value.dateRange,
    set: (v) => { filters.value.dateRange = v }
  })
  const statusFilter = computed({
    get: () => filters.value.status,
    set: (v) => { filters.value.status = v }
  })

  const products = ref([])
  const partners = ref([])

  // 传入共享 products ref：表单自动带价与下拉选项必须同源
  const orderForm = useOrderForm({ orderType, api, onSuccess: loadData, autoFillPrice, products })

  async function loadOptions(getPartnersFn) {
    try {
      const [pRes, partRes] = await Promise.all([
        productsApi.getProducts({ page: 1, page_size: 1000 }),
        getPartnersFn({ page: 1, page_size: 1000 })
      ])
      products.value = pRes.items || pRes
      partners.value = partRes.items || partRes
    } catch (e) { handleError(e, { defaultMsg: '产品/伙伴列表加载失败，部分下拉选项不可用，请刷新重试' }) }
  }

  useAccountAwareData(loadData)
  enumsStore.fetchEnums()

  return {
    list, loading, status, empty, keyword, dateRange, statusFilter, filters, pagination,
    loadData, search, resetFilters: reset, exportData, getSummaries,
    orderForm, enumsStore, products, partners, loadOptions
  }
}
