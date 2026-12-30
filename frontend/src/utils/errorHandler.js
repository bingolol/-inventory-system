import { ElMessage, ElMessageBox } from 'element-plus'
import axios from 'axios'

// Action 处理器：根据后端返回的 action 指令决定前端行为
const ACTION_HANDLERS = {
  none: (errorInfo) => {
    const msg = errorInfo.message || '操作失败'
    console.warn(`[${errorInfo.code}]`, msg, errorInfo.data || '')
    ElMessage.error(msg)
  },

  retry: (errorInfo, callbacks) => {
    if (callbacks.onRetry) {
      ElMessageBox.confirm(
        `${errorInfo.message}，是否重试？`,
        '操作失败',
        { confirmButtonText: '重试', cancelButtonText: '取消', type: 'warning' }
      ).then(callbacks.onRetry).catch(() => {})
    } else {
      ElMessage.error(errorInfo.message)
    }
  },

  user_confirm: (errorInfo, callbacks) => {
    const { confirm_text, options } = errorInfo.action_data
    const confirmBtn = options?.[0] || '确认'
    const cancelBtn = options?.[1] || '取消'

    ElMessageBox.confirm(
      confirm_text || errorInfo.message,
      '请确认',
      { confirmButtonText: confirmBtn, cancelButtonText: cancelBtn, type: 'warning' }
    ).then(() => callbacks.onConfirm?.(errorInfo)).catch(() => {})
  },

  user_input: (errorInfo) => {
    ElMessage.error(errorInfo.message)
    // 尝试高亮表单字段
    const firstField = errorInfo.data?.field
    if (firstField) {
      setTimeout(() => {
        const el = document.querySelector(
          `.el-form-item[data-prop="${firstField}"], .el-form-item[prop="${firstField}"], [name="${firstField}"]`
        )
        el?.scrollIntoView({ behavior: 'smooth', block: 'center' })
      }, 100)
    }
  },

  user_select: (errorInfo, callbacks) => {
    const { options } = errorInfo.action_data
    if (options?.length) {
      ElMessageBox.confirm(
        errorInfo.message,
        '请选择',
        { confirmButtonText: options[0], cancelButtonText: options[1] || '取消', type: 'info' }
      ).then(() => callbacks.onSelect?.(options[0])).catch(() => {})
    } else {
      ElMessage.error(errorInfo.message)
    }
  },

  login: () => {
    ElMessage.warning('登录已过期，请重新登录')
    setTimeout(() => { window.location.href = '/login' }, 1500)
  },

  contact_admin: (errorInfo) => {
    const msg = errorInfo.message || '操作失败'
    console.error('[SYSTEM_ERROR]', errorInfo.code, msg, errorInfo.data)
    ElMessage.error(msg)
  },
}

/**
 * 解析后端错误响应，提取结构化信息
 */
export function parseError(error) {
  // 晚到写入不是取消或失败；应用已单独显示原账本核对，不重复弹窗。
  if (error?.code === 'LEDGER_RESULT_REQUIRES_REVIEW') {
    return {
      code: error.code,
      message: error.message,
      action: 'none',
      action_data: {},
      data: {},
      status: 0,
      ai_instruction: 'STOP_RETRYING. 账本已切换，请回到原账本核对本次操作，不要重复提交。',
    }
  }

  // 主动取消不是失败：静默返回，不能冒充网络错误去诱导用户重试
  if (axios.isCancel(error) || error?.code === 'ERR_CANCELED' || error?.name === 'CanceledError') {
    return {
      code: 'CANCELLED',
      message: '请求已取消',
      action: 'none',
      action_data: {},
      data: {},
      ai_instruction: '',
      status: 0,
      cancelled: true,
    }
  }

  // 新格式：{ error: { code, message, action, action_data, data, ai_instruction } }
  if (error.response?.data?.error) {
    const { code, message, action, action_data, data, ai_instruction } = error.response.data.error
    return {
      code: code || 'UNKNOWN',
      message: message || '操作失败',
      action: action || 'none',
      action_data: action_data || {},
      data: data || {},
      ai_instruction: ai_instruction || '',
      status: error.response.status,
    }
  }

  // 兼容旧格式：{ detail: "..." }
  if (error.response?.data?.detail) {
    const detail = error.response.data.detail
    const message = typeof detail === 'string'
      ? detail
      : Array.isArray(detail)
        ? detail.map(d => `${d.loc?.join('.')}: ${d.msg}`).join('; ')
        : String(detail)
    return { code: 'UNKNOWN', message, action: 'none', action_data: {}, data: {}, ai_instruction: '', status: error.response.status }
  }

  // 超时：与网络断开区分，文案不诱导用户对已执行的操作重复提交
  if (error?.code === 'ECONNABORTED' || error?.code === 'ETIMEDOUT' || /timeout/i.test(error?.message || '')) {
    return {
      code: 'TIMEOUT',
      message: '请求超时，请稍后重试',
      action: 'none',
      action_data: {},
      data: {},
      ai_instruction: '请求超时，结果未知；不要自动重复提交，先核对业务状态。',
      status: 0,
    }
  }

  // 真正的网络错误：请求已发出但没有拿到响应
  if (!error.response && error.config) {
    // 不声称可自动重试：全仓没有 onRetry 调用方，且重复提交有重复计提风险
    return { code: 'NETWORK_ERROR', message: '网络连接失败，请检查网络', action: 'none', action_data: {}, data: {}, ai_instruction: 'STOP_RETRYING. 网络连接失败，请检查网络后重试。', status: 0 }
  }

  // 无 config 的本地错误（组件内普通 JS 错误、请求拦截器本地拒绝）不是网络故障
  if (!error.response) {
    return { code: 'UNKNOWN_ERROR', message: error.message || '未知错误', action: 'none', action_data: {}, data: {}, ai_instruction: '', status: 0 }
  }

  // 其他
  return { code: 'UNKNOWN', message: error.message || '未知错误', action: 'none', action_data: {}, data: {}, ai_instruction: '', status: error.response?.status }
}

/**
 * 结果未知判定：请求已发出但没有拿到业务结论时，不能当作失败让用户重试。
 * 判据：无 response（网络中断/超时/连接被重置）或 5xx；4xx 有明确业务原因，属于「已知失败」。
 * 主动取消也不是结果未知：请求没有到达后端，不存在「可能已入账」。
 */
export function isResultUnknown(error) {
  if (axios.isCancel(error)) return false
  const status = error?.response?.status
  if (!status) return true   // 超时、断网、连接被重置
  return status >= 500        // 4xx 有明确业务原因，属于「已知失败」
}

/**
 * 统一错误处理器（增强版）
 *
 * @param {Error} error - Axios 错误对象
 * @param {Object} options
 * @param {string} [options.defaultMsg='操作失败'] - 默认错误消息
 * @param {Function} [options.onRetry] - 重试回调
 * @param {Function} [options.onConfirm] - 确认回调
 * @param {Function} [options.onSelect] - 选择回调
 * @param {'auto'|'silent'|'message'} [options.feedback='auto'] - 反馈方式
 * @returns {Object} errorInfo - 结构化错误信息
 */
export function handleError(error, options = {}) {
  const {
    defaultMsg = '操作失败',
    onRetry = null,
    onConfirm = null,
    onSelect = null,
    feedback = 'auto',
  } = options

  const errorInfo = parseError(error)

  // 取消不提示：被取消的请求不是失败
  if (errorInfo.code === 'CANCELLED' || errorInfo.code === 'LEDGER_RESULT_REQUIRES_REVIEW') {
    console.debug('[API Cancelled]', errorInfo)
    return errorInfo
  }

  // 用 defaultMsg 兜底空消息
  if (!errorInfo.message || errorInfo.message === '未知错误') {
    errorInfo.message = defaultMsg
  }

  // 静默模式：只记日志不弹消息
  if (feedback === 'silent') {
    console.error('[API Error]', errorInfo)
    return errorInfo
  }

  // 根据 action 分发到对应处理器
  const handler = ACTION_HANDLERS[errorInfo.action] || ACTION_HANDLERS.none
  handler(errorInfo, { onRetry, onConfirm, onSelect })

  console.error('[API Error]', errorInfo)
  return errorInfo
}
