import { computed, ref } from 'vue'
import { usePagination } from './usePagination'
import { handleError } from '../utils/errorHandler'
import { formatMoney } from '../utils/format'
import { decodePage, readStateText } from './readResource'
import {httpReadResource} from './readAdapters'
import {createLedgerScope} from '../utils/ledgerScope'

/**
 * 通用列表数据加载 composable（全站列表页统一入口）
 *
 * 统一封装 list / loading / status / empty / pagination / filters / search / reset，
 * 可选封装导出与合计行。原 useOrderList 的能力已并入本模块。
 *
 * 取数走 readResource（#368）：结构解码失败（缺 items、items 非数组）落 error，
 * 请求失败与「确实没有数据」严格分开——页面按 status 显示，不再把失败渲染成空表。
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
 * @param {string} [config.emptyText='暂无数据'] - 成功且确实为空时的空态文案
 */
export function useList(config) {
  const {
    api,
    method = 'getList',
    staticParams = {},
    defaultFilters = {},
    defaultPageSize = 20,
    buildParams = (filters) => filters,
    transform,
    onError,
    exportType,
    summaryColumn,
    summaryLabel = '合计',
    emptyText = '暂无数据'
  } = config

  const authority=createLedgerScope()
  const filters = ref({ ...defaultFilters })

  const pagination = usePagination({
    defaultPageSize,
    onPageChange: () => loadData()
  })

  function buildBodyParams() {
    return { ...staticParams, ...buildParams(filters.value) }
  }

  function requestParams() {
    return {
      page: pagination.page.value,
      page_size: pagination.pageSize.value,
      ...buildBodyParams()
    }
  }

  // 列表是取数资源：解码交给 decodePage（items 必须是数组），
  // 调用方的 transform 只做字段归一，不再自己兜 `|| []` / `|| 0`。
  const resource = httpReadResource({
    key: () => JSON.stringify(requestParams()),
    request: scope => api[method](requestParams(),scope),
    decode: (raw) => {
      const page = decodePage(raw, { label: '列表' })
      const normalized = transform ? transform(raw) : {}
      return {
        items: Array.isArray(normalized.items) ? normalized.items : page.items,
        total: normalized.total ?? page.total,
        summary: normalized.summary ?? page.raw.summary ?? null,
      }
    },
    isEmpty: (data) => data.items.length === 0,
    label: '列表',
  })

  const list = computed(() => (resource.status.value === 'success' ? resource.data.value.items : []))
  const loading = computed(() => resource.status.value === 'loading')
  // 后端按整个筛选集聚合的合计对象（如 { total_price: '123.45' }）；缺值显示占位符
  const summary = computed(() => (resource.status.value === 'success' ? resource.data.value.summary : null))

  // 分页总数跟随成功结果；失败时保留上一次的页码与总数，避免翻页状态被错误清空
  const syncPagination = () => {
    if (resource.status.value !== 'success') return
    if (resource.data.value.total !== null) pagination.total.value = resource.data.value.total
  }

  async function loadData() {
    const current=await resource.reload()
    if(!current&&resource.status.value!=='error')return false
    syncPagination()
    if (resource.status.value === 'error') {
      if (onError) onError(resource.error.value)
      else handleError(resource.error.value, { defaultMsg: '加载失败' })
    }
    return current&&resource.status.value==='success'
  }

  async function exportData(format) {
    if (!exportType) return
    const snapshot=authority.capture(),params=buildBodyParams()
    if(!snapshot.verified)return
    try {
      const { default: exportApi } = await import('../api/export')
      if(!authority.same(snapshot))return
      await exportApi.exportFile(exportType, format, params,snapshot)
    } catch (e) {
      if(authority.same(snapshot))handleError(e, { defaultMsg: '导出失败' })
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

  // 表格空态文案：取数中 / 取数失败 / 确实没有数据，三种情形不同话术
  const emptyText_ = computed(() => readStateText(
    resource.status.value, resource.empty.value, emptyText))

  return {
    list,
    loading,
    status: resource.status,
    error: resource.error,
    errorMessage: resource.errorMessage,
    empty: resource.empty,
    emptyText: emptyText_,
    filters,
    pagination,
    summary,
    loadData,
    reload: loadData,
    search,
    reset,
    ...(exportType ? { exportData } : {}),
    ...(summaryColumn ? { getSummaries } : {})
  }
}
