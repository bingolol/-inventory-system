import { computed, ref } from 'vue'
import { parseError } from '../utils/errorHandler'

/**
 * 前端取数资源（ReadResource）
 *
 * 一个深模块管住「请求 → 结构解码 → 状态发布」这三步，页面只消费
 * status / data / error / empty / reload 五个出口，不再自己写
 * `catch → []`、`items || []`、`?? 0`、三态判断与竞态检查。
 *
 * 不变量：
 * 1. status 只有 loading / error / success 三种；初始即 loading（首屏还没回来不是失败）。
 * 2. data 只在成功且解码通过后发布；失败时清空，不留下可冒充成功的数据。
 * 3. empty 只由「成功 + 合法空数据」派生，loading 与 error 都不是空。
 * 4. 请求键（账本 + 筛选 + 分页）变化后，旧请求的返回不得覆盖新状态；
 *    只有「最新一代且请求键未变」的响应可以提交。
 * 5. 解码失败（缺必填键、类型错误、items 非数组）一律落 error，不折成成功空。
 * 6. 读层不弹 Toast：错误信息只放进 error，由页面决定怎么展示（避免一次失败弹多次）。
 */

export const RESOURCE_LOADING = 'loading'
export const RESOURCE_ERROR = 'error'
export const RESOURCE_SUCCESS = 'success'

/** 取数占位文案：与 utils/metricText 的三态口径一致 */
export const READ_PENDING_TEXT = '取数中…'
export const READ_FAILED_TEXT = '取数失败'

/**
 * 结构解码失败：响应到了但不合契约（缺键、类型错、非数组 items、枚举域漂移）。
 * 它与网络失败不同，但对页面是同一件事——没拿到可信数据。
 */
export class DecodeError extends Error {
  constructor(message) {
    super(message)
    this.name = 'DecodeError'
    this.code = 'RESOURCE_DECODE_ERROR'
  }
}

const isPlainObject = (value) => (
  value !== null && typeof value === 'object' && !Array.isArray(value)
)

function requireObject(raw, label) {
  if (!isPlainObject(raw)) {
    throw new DecodeError(`${label}响应不是对象，无法读取字段`)
  }
  return raw
}

/**
 * 金额/数量字段解码：缺键报错，null 保留为 null（缺证），数值原样。
 * 空串与无法转成有限数的值都算类型错误——「没取到」只能由 null 表达。
 * @param {object} raw 响应对象
 * @param {string[]} keys 必填响应键
 * @param {{label?: string}} [options]
 * @returns {Record<string, number|null>}
 */
export function decodeNumbers(raw, keys, { label = '' } = {}) {
  const source = requireObject(raw, label)
  const out = {}
  for (const key of keys) {
    if (!(key in source)) {
      throw new DecodeError(`${label}响应缺少字段 ${key}`)
    }
    const value = source[key]
    if (value === null || value === undefined) {
      out[key] = null
      continue
    }
    if (value === '') {
      throw new DecodeError(`${label}字段 ${key} 是空串，缺值必须为 null`)
    }
    const numeric = Number(value)
    if (!Number.isFinite(numeric)) {
      throw new DecodeError(`${label}字段 ${key} 不是数字：${String(value)}`)
    }
    out[key] = numeric
  }
  return out
}

/**
 * 必填键解码：只校验存在与类型，不做值翻译。
 * @param {object} raw
 * @param {Record<string, 'array'|'object'|'string'|'number'|'boolean'>} spec
 * @param {{label?: string}} [options]
 */
export function decodeFields(raw, spec, { label = '' } = {}) {
  const source = requireObject(raw, label)
  const out = {}
  for (const [key, type] of Object.entries(spec)) {
    if (!(key in source)) {
      throw new DecodeError(`${label}响应缺少字段 ${key}`)
    }
    const value = source[key]
    const actual = Array.isArray(value) ? 'array' : typeof value
    if (actual !== type) {
      throw new DecodeError(`${label}字段 ${key} 类型错误：期望 ${type}，实得 ${actual}`)
    }
    out[key] = value
  }
  return out
}

/**
 * 列表解码：响应必须是数组（预警、分类等直接返回数组的端点）。
 */
export function decodeList(raw, { label = '' } = {}) {
  if (!Array.isArray(raw)) {
    throw new DecodeError(`${label}响应不是数组`)
  }
  return raw
}

/**
 * 分页列表解码：items 必须是数组，total 必须是有限数。
 * 缺 items / 非数组 items 一律报错——空数组是「成功且没有数据」，不是兜底值。
 */
export function decodePage(raw, { label = '', itemsKey = 'items', totalKey = 'total' } = {}) {
  const source = requireObject(raw, label)
  if (!(itemsKey in source)) {
    throw new DecodeError(`${label}响应缺少字段 ${itemsKey}`)
  }
  if (!Array.isArray(source[itemsKey])) {
    throw new DecodeError(`${label}的 ${itemsKey} 不是数组`)
  }
  if (!(totalKey in source)) {
    throw new DecodeError(`${label}响应缺少字段 ${totalKey}`)
  }
  const rawTotal = source[totalKey]
  if (rawTotal === null || rawTotal === undefined || rawTotal === '') {
    throw new DecodeError(`${label}的 ${totalKey} 不是数字`)
  }
  const total = Number(rawTotal)
  if (!Number.isFinite(total)) {
    throw new DecodeError(`${label}的 ${totalKey} 不是数字`)
  }
  return { items: source[itemsKey], total, raw: source }
}

/**
 * 枚举信封解码（/api/enums）：values 必须存在，每个域是数组或「键 → 数组」的字典。
 *
 * 标签与值集的关系分两类，判据不同：
 * - 有值集的域：标签键必须落在值集内，多出来的标签就是键集漂移（前后端值集不一致）。
 * - 只有标签、没有值集的域（后端 ENUM_LABELS 里纯文案域，如 intake_business_kind）：
 *   原样保留，供界面按取值取文案；它们没有值集可比，不参与漂移判定。
 *
 * 任何一域结构不合契约都整体报错——半份枚举比没有枚举更危险。
 * @returns {{values: Record<string, string[]|Record<string, string[]>>, labels: Record<string, Record<string,string>>}}
 */
export function decodeEnumsEnvelope(payload) {
  const source = requireObject(payload, '枚举')
  if (!isPlainObject(source.values)) {
    throw new DecodeError('枚举响应缺少 values')
  }
  if (source.labels !== undefined && source.labels !== null && !isPlainObject(source.labels)) {
    throw new DecodeError('枚举响应的 labels 不是对象')
  }
  const labelSource = source.labels || {}
  const values = {}
  const labels = {}
  for (const [domain, list] of Object.entries(source.values)) {
    const domainLabels = labelSource[domain] === undefined ? {} : labelSource[domain]
    if (!isPlainObject(domainLabels)) {
      throw new DecodeError(`枚举域 ${domain} 的标签不是对象`)
    }
    if (Array.isArray(list)) {
      if (list.some(item => typeof item !== 'string')) {
        throw new DecodeError(`枚举域 ${domain} 含非字符串取值`)
      }
      for (const key of Object.keys(domainLabels)) {
        if (!list.includes(key)) {
          throw new DecodeError(`枚举域 ${domain} 的标签键 ${key} 不在值集里（键集漂移）`)
        }
      }
      values[domain] = [...list]
      labels[domain] = { ...domainLabels }
      continue
    }
    if (!isPlainObject(list)) {
      throw new DecodeError(`枚举域 ${domain} 既不是数组也不是字典`)
    }
    const grouped = {}
    for (const [group, groupValues] of Object.entries(list)) {
      if (!Array.isArray(groupValues) || groupValues.some(item => typeof item !== 'string')) {
        throw new DecodeError(`枚举域 ${domain}.${group} 不是字符串数组`)
      }
      grouped[group] = [...groupValues]
    }
    values[domain] = grouped
    labels[domain] = { ...domainLabels }
  }
  // 纯文案域：只有标签没有值集，原样保留（界面按取值取中文，不造选项）
  for (const [domain, domainLabels] of Object.entries(labelSource)) {
    if (domain in values) continue
    if (!isPlainObject(domainLabels)) {
      throw new DecodeError(`枚举域 ${domain} 的标签不是对象`)
    }
    labels[domain] = { ...domainLabels }
  }
  return { values, labels }
}

/**
 * 取某个枚举域的选项；域缺失或值集为空都报错，不返回空数组冒充「没有选项」。
 * @param {{values: Record<string, any>, labels: Record<string, any>}|null} enums 已解码的枚举信封
 * @param {string} domain
 * @returns {{values: string[], labels: Record<string,string>, options: {value: string, label: string}[]}}
 */
export function decodeEnumDomain(enums, domain) {
  if (!enums || !isPlainObject(enums.values)) {
    throw new DecodeError('枚举尚未加载，无法提供选项')
  }
  const values = enums.values[domain]
  if (!Array.isArray(values)) {
    throw new DecodeError(`枚举域 ${domain} 未下发`)
  }
  if (!values.length) {
    throw new DecodeError(`枚举域 ${domain} 值集为空`)
  }
  const labels = enums.labels?.[domain] || {}
  return {
    values: [...values],
    labels: { ...labels },
    options: values.map(value => ({ value, label: labels[value] ?? value }))
  }
}

/** 把任意异常归一成结构化错误信息（复用统一错误解析，读层不弹提示） */
export function toReadError(error, label = '') {
  if (error instanceof DecodeError) {
    return {
      code: error.code,
      message: error.message,
      action: 'none',
      action_data: {},
      data: {},
      ai_instruction: '',
      status: 0,
      decode: true,
    }
  }
  const info = parseError(error)
  if (label && (!info.message || info.message === '未知错误')) {
    info.message = `${label}读取失败`
  }
  return info
}

/**
 * 表格空态文案：loading 与 error 不得说成「暂无数据」。
 * @param {'loading'|'error'|'success'} status
 * @param {boolean} empty
 * @param {string} emptyText 成功且确实为空时的文案
 */
export function readStateText(status, empty, emptyText) {
  if (status === RESOURCE_LOADING) return READ_PENDING_TEXT
  if (status === RESOURCE_ERROR) return READ_FAILED_TEXT
  return empty ? emptyText : ''
}

/**
 * 创建一个取数资源。
 *
 * @param {object} options
 * @param {() => Promise<any>} options.load 发请求（HTTP Adapter 或 Fake Adapter，形状一致）
 * @param {(raw: any) => any} options.decode 结构解码；不合契约必须抛 DecodeError
 * @param {() => any} [options.key] 请求键：账本 + 筛选 + 分页，键变即作废旧一代请求
 * @param {(data: any) => boolean} [options.isEmpty] 合法空数据的判据，缺省为 false
 * @param {string} [options.label] 错误文案前缀（如「库存预警」）
 */
export function createReadResource({
  load,
  decode,
  key = () => null,
  isEmpty = () => false,
  label = '',
}) {
  const status = ref(RESOURCE_LOADING)
  const data = ref(null)
  const error = ref(null)
  let generation = 0

  const empty = computed(() => status.value === RESOURCE_SUCCESS && isEmpty(data.value))
  const errorMessage = computed(() => error.value?.message || '')
  const reload = async () => {
    const requestKey = key()
    const current = ++generation
    status.value = RESOURCE_LOADING
    data.value=null
    error.value = null
    // 只有最新一代且请求键未变（账本/筛选没换）的响应可以提交状态
    const stillCurrent = () => current === generation && key() === requestKey
    try {
      const raw = await load()
      if (!stillCurrent()) return false
      data.value = decode(raw)
      status.value = RESOURCE_SUCCESS
      return true
    } catch (e) {
      if (!stillCurrent()) return false
      data.value = null
      error.value = toReadError(e, label)
      status.value = RESOURCE_ERROR
      return false
    }
  }

  /** 作废在途请求：换账本/换筛选时先调它，迟到响应就不会再写状态 */
  const invalidate = () => { generation += 1;status.value=RESOURCE_LOADING;data.value=null;error.value=null }

  return { status, data, error, errorMessage, empty, reload, invalidate }
}
