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
 * 合计口径（#180）：合计行只展示后端在列表响应 `summary` 中按**整个筛选集**
 * 聚合好的数字（键名 = summaryColumn 列名）；严禁在前端对当前页 items 求和
 * 冒充"合计"——数据超过一页就会静默少算（#174 的原始故障形态）。
 *
 * @param {Object} config
 * @param {Object} config.api - API 对象
 * @param {string} [config.method='getList'] - API 方法名
 * @param {Object} [config.staticParams={}] - 每次请求都带的固定参数
 * @param {Object} [config.defaultFilters={}] - 筛选默认值（reset 恢复到这里）
 * @param {number} [config.defaultPageSize=20] - 默认页大小
 * @param {Function} [config.buildParams] - 将 filters 转成 API 参数，(filters) => params
 * @param {Function} [config.transform] - 解析响应，(res) => { items, total, summary? }
 * @param {Function} [config.onError] - 自定义错误处理
 * @param {string} [config.exportType] - 导出类型（如 'sales'），传入后提供 exportData(format)
 * @param {string} [config.summaryColumn] - 合计列字段名；合计取 res.summary[summaryColumn]
 * @param {string} [config.summaryLabel='合计'] - 合计行首列文案（后端全量口径）
 */
export function useList(config) {
  const {
    api,
    method = 'getList',
    staticParams = {},
    defaultFilters = {},
    defaultPageSize = 20,
    buildParams = (filters) => filters,
    transform = (res) => ({ items: res.items || [], total: res.total || 0, summary: res.summary ?? null }),
    onError,
    exportType,
    summaryColumn,
    summaryLabel = '合计'
  } = config

  const list = ref([])
  const loading = ref(false)
  const filters = ref({ ...defaultFilters })
  // 后端按整个筛选集聚合的合计对象（如 { total_price: '123.45' }）；缺值显示占位符
  const summary = ref(null)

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
      summary.value = data.summary ?? res?.summary ?? null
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
    const { columns } = param
    const sums = []
    const totalColumnIndex = columns.findIndex(column => column.property === summaryColumn)
    const backendTotal = summary.value ? summary.value[summaryColumn] : null
    columns.forEach((column, index) => {
      if (index === 0) { sums[index] = summaryLabel; return }
      if (index === totalColumnIndex) {
        // 只展示后端全量合计；后端没给合计时显示占位符，绝不回退成"本页之和"（#180）
        const numeric = backendTotal === null || backendTotal === undefined || backendTotal === ''
          ? null : Number(backendTotal)
        sums[index] = numeric === null || Number.isNaN(numeric) ? '—' : `¥${formatMoney(numeric)}`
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
    summary,
    loadData,
    search,
    reset,
    ...(exportType ? { exportData } : {}),
    ...(summaryColumn ? { getSummaries } : {})
  }
}
