import { ref } from 'vue'
import { usePagination } from './usePagination'
import { handleError } from '../utils/errorHandler'
import { formatMoney } from '../utils/format'

/**
 * 通用列表数据加载 composable（全站列表页统一入口）
 *
 * 统一封装 list / loading / pagination / filters / search / reset / error 处理，
 * 可选封装导出与合计行。原 useOrderList 的能力已并入本模块。
 *
 * @param {Object} config
 * @param {Object} config.api - API 对象
 * @param {string} [config.method='getList'] - API 方法名
 * @param {Object} [config.staticParams={}] - 每次请求都带的固定参数
 * @param {Object} [config.defaultFilters={}] - 筛选默认值（reset 恢复到这里）
 * @param {number} [config.defaultPageSize=20] - 默认页大小
 * @param {Function} [config.buildParams] - 将 filters 转成 API 参数，(filters) => params
 * @param {Function} [config.transform] - 解析响应，(res) => { items, total }
 * @param {Function} [config.onError] - 自定义错误处理
 * @param {string} [config.exportType] - 导出类型（如 'sales'），传入后提供 exportData(format)
 * @param {string} [config.summaryColumn] - 合计行求和的字段名，传入后提供 getSummaries
 * @param {string} [config.summaryLabel='合计'] - 合计行首列文案
 */
export function useList(config) {
  const {
    api,
    method = 'getList',
    staticParams = {},
    defaultFilters = {},
    defaultPageSize = 20,
    buildParams = (filters) => filters,
    transform = (res) => ({ items: res.items || [], total: res.total || 0 }),
    onError,
    exportType,
    summaryColumn,
    summaryLabel = '合计'
  } = config

  const list = ref([])
  const loading = ref(false)
  const filters = ref({ ...defaultFilters })

  const pagination = usePagination({
    defaultPageSize,
    onPageChange: loadData
  })

  function buildBodyParams() {
    return { ...staticParams, ...buildParams(filters.value) }
  }

  async function loadData() {
    loading.value = true
    try {
      const requestParams = {
        page: pagination.page.value,
        page_size: pagination.pageSize.value,
        ...buildBodyParams()
      }
      const res = await api[method](requestParams)
      const data = transform(res)
      list.value = data.items
      pagination.total.value = data.total
    } catch (e) {
      if (onError) {
        onError(e)
      } else {
        handleError(e, { defaultMsg: '加载失败' })
      }
    } finally {
      loading.value = false
    }
  }

  async function exportData(format) {
    if (!exportType) return
    try {
      const { default: exportApi } = await import('../api/export')
      await exportApi.exportFile(exportType, format, buildBodyParams())
    } catch (e) {
      handleError(e, { defaultMsg: '导出失败' })
    }
  }

  function getSummaries(param) {
    const { columns, data } = param
    const sums = []
    const totalColumnIndex = columns.findIndex(column => column.property === summaryColumn)
    columns.forEach((column, index) => {
      if (index === 0) { sums[index] = summaryLabel; return }
      if (index === totalColumnIndex) {
        const total = data.reduce((prev, item) => prev + (Number(item[summaryColumn]) || 0), 0)
        sums[index] = `¥${formatMoney(total)}`
      } else {
        sums[index] = ''
      }
    })
    return sums
  }

  function search() {
    pagination.resetPage()
    loadData()
  }

  function reset() {
    filters.value = { ...defaultFilters }
    pagination.resetPage()
    loadData()
  }

  return {
    list,
    loading,
    filters,
    pagination,
    loadData,
    search,
    reset,
    ...(exportType ? { exportData } : {}),
    ...(summaryColumn ? { getSummaries } : {})
  }
}
