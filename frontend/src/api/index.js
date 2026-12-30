import axios from 'axios'
import { useAccountStore } from '../stores/account'
import { useAuthStore } from '../stores/auth'
import { handleError } from '../utils/errorHandler'
import { redirectToLogin } from '../utils/authPath'
import { verifyConnection } from './instanceConnection'
const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || ''
const baseURL = import.meta.env.VITE_API_BASE_URL
  ? `${import.meta.env.VITE_API_BASE_URL}/api`
  : '/api'
const api = axios.create({
  baseURL,
  timeout: 10000
})
export { baseURL, handleError }
export const resolveImageUrl = (url) => {
  if (!url) return ''
  if (url.startsWith('http')) return url
  return `${API_BASE_URL}${url}`
}
let _isRefreshing = false
let _pendingRequests = []
function _onRefreshed(token) {
  _pendingRequests.forEach(({ resolve }) => resolve(token))
  _pendingRequests = []
}
function _onRefreshFailed(err) {
  _pendingRequests.forEach(({ reject }) => reject(err))
  _pendingRequests = []
}
function _addPendingRequest(resolve, reject) {
  _pendingRequests.push({ resolve, reject })
}

// 身份预检缓存：同一实例短 TTL 内复用校验结果，把每请求的 health 双倍往返收敛为一次。
// 安全语义不变：首次请求强校验、每请求仍带 X-Instance-ID、后端 InstanceBindingMiddleware
// 对过期身份的写入返回 409 INSTANCE_MISMATCH 兜底（命中即失效缓存，下一请求重新强校验）。
const IDENTITY_TTL_MS = 3000
const _identityCache = { identity: null, at: 0, inflight: null }

function _invalidateIdentityCache() {
  _identityCache.identity = null
  _identityCache.at = 0
}

async function _loadIdentity() {
  if (_identityCache.identity && Date.now() - _identityCache.at < IDENTITY_TTL_MS) {
    return _identityCache.identity
  }
  if (!_identityCache.inflight) {
    _identityCache.inflight = (async () => {
      try {
        const health = await axios.get(`${baseURL}/health`, { timeout: 8000 })
        const identity = verifyConnection(health.data)
        _identityCache.identity = identity
        _identityCache.at = Date.now()
        return identity
      } finally {
        _identityCache.inflight = null
      }
    })()
  }
  return _identityCache.inflight
}

// 仅供单测重置模块级缓存
export function _resetIdentityCacheForTests() {
  _invalidateIdentityCache()
  _identityCache.inflight = null
}

api.interceptors.request.use(async config => {
  const accountStore = useAccountStore()
  const accountPath = /^\/accounts\/(\d+)(?:\/|$)/.exec(config.url || '')
  const pathId = accountPath?.[1]
  config._boundAccountId ??= pathId || accountStore.currentAccountId
  const requestAccountId = String(config._boundAccountId || '')
  const targetAccount = () => pathId
    ? accountStore.accounts.find(item => String(item.id) === pathId)
    : accountStore.currentAccount
  config._boundLedgerUid ??= targetAccount()?.ledger_uid || ''
  let identity
  try {
    identity = await _loadIdentity()
    accountStore.connectionError = ''
  } catch (error) {
    const failure = axios.isAxiosError(error)
      ? new Error('无法读取服务身份，已停止请求。请检查服务是否启动。原始信息：' + error.message)
      : error
    accountStore.connectionError = failure.message || '连接核对失败，请检查启动的项目。'
    throw failure
  }
    if (config._boundNoInvoiceUsername && config._boundNoInvoiceUsername !== useAuthStore().username) {
    throw new Error('原请求所属登入账号已切换，本次请求已取消。')
  }
  if (config._boundInstanceId && config._boundInstanceId !== identity.instance_id) {
    throw new Error('原请求所属实例已切换，本次请求已取消，请在正确实例重新操作。')
  }
  config._boundInstanceId = identity.instance_id
  accountStore.bindInstance(identity.instance_id)
  config.headers['X-Instance-ID'] = identity.instance_id
  if (config._skipAuth) {
    delete config.headers['Authorization']
    delete config.headers['X-Account-ID']
    delete config.headers['X-Ledger-UID']
    delete config.headers['X-Operator']
    return config
  }
  const method = config.method?.toUpperCase() || 'GET'
  // GET /enums 是账本无关的全局枚举（后端 main.py 直读常量，不读账本），
  // 初始化/登录页无账本时也必须可用——不列进来会在拦截器里被本地拒绝，
  // 表现为「系统选项加载失败」且网络层看不到该请求。
  const PUBLIC_ENDPOINTS = ['GET /accounts', 'POST /accounts', 'GET /health', 'GET /enums']
  const isPublic = config.url?.startsWith('/auth/') || PUBLIC_ENDPOINTS.includes(`${method} ${config.url}`)
  if (!isPublic && !(method === 'POST' && config.url === '/backup/hot')) {
    const accountId = requestAccountId
    if (!accountId || !config._boundLedgerUid) {
      return Promise.reject({ response: { data: { error: {
        code: 'NO_ACCOUNT', message: '请重新选择账本；如果无法选择，请检查前端和后端是否为同一版本。', action: 'none'
      } } } })
    }
    if ((pathId || accountStore.currentAccountId) !== requestAccountId
        || targetAccount()?.ledger_uid !== config._boundLedgerUid) {
      return Promise.reject({ response: { data: { error: {
        code: 'ACCOUNT_CHANGED', message: '该请求的账本已切换或更换，本次没有执行。请核对原业务后重新打开表单。', action: 'none'
      } } } })
    }
    config.headers['X-Account-ID'] = accountId
    config.headers['X-Ledger-UID'] = config._boundLedgerUid
  }
  if (!isPublic && method !== 'GET' && method !== 'HEAD') {
    config.headers['X-Operator'] = 'user'
  }
  const token = localStorage.getItem('auth_access_token')
  if (token) {
    config.headers['Authorization'] = `Bearer ${token}`
  }
  return config
})
api.interceptors.response.use(
  res => {
    if (res.status === 202 && res.data?._pending_confirm === undefined && res.data?.confirm_token) {
      if (typeof window !== 'undefined' && window.__confirmDialogPoll) {
        window.__confirmDialogPoll()
      }
      return { _pending_confirm: true, ...res.data }
    }
    if (res.config.responseType === 'blob') {
      return res
    }
    return res.data
  },
  async err => {
    const originalRequest = err.config
    // 401 自动刷新 token（跳过认证相关请求自身）
    if (err.response?.status === 401
      && !originalRequest._retry
      && !originalRequest.url?.includes('/auth/login')
      && !originalRequest.url?.includes('/auth/refresh')
      && !originalRequest.url?.includes('/auth/logout')
      && !originalRequest.url?.includes('/auth/change-password')
    ) {
      if (_isRefreshing) {
        return new Promise((resolve, reject) => {
          _addPendingRequest(newToken => {
            originalRequest.headers['Authorization'] = `Bearer ${newToken}`
            resolve(api(originalRequest))
          }, () => reject(err))
        })
      }
      originalRequest._retry = true
      _isRefreshing = true
      const authStore = useAuthStore()
      const refreshToken = authStore.refreshToken
      if (!refreshToken) {
        _isRefreshing = false
        authStore.logout()
        // P1-2：已在登录页时不再赋值 location.href，否则同址重载会无限循环
        redirectToLogin(window.location.pathname)
        return Promise.reject(err)
      }
      try {
        const data = await api.post('/auth/refresh', { refresh_token: refreshToken }, { _skipAuth: true })
        const newToken = data.access_token
        authStore.accessToken = newToken
        // 刷新令牌每次轮换：不保存新值会导致下一次 401 时拿着已作废的旧令牌
        if (data.refresh_token) authStore.refreshToken = data.refresh_token
        authStore.expiresAt = Date.now() + (data.expires_in || 7200) * 1000
        authStore._persist()
        _onRefreshed(newToken)
        _isRefreshing = false
        originalRequest.headers['Authorization'] = `Bearer ${newToken}`
        return api(originalRequest)
      } catch (refreshErr) {
        _isRefreshing = false
        _onRefreshFailed(refreshErr)
        authStore.logout()
        redirectToLogin(window.location.pathname)
        return Promise.reject(refreshErr)
      }
    }
    const errData = err.response?.data
    if (errData?.error) {
      console.error(`[API Error] ${errData.error.code}: ${errData.error.message}`, errData.error)
      if (errData.error.code === 'INSTANCE_MISMATCH') {
        // 后端身份兜底命中：缓存已过期，立即失效以便下一请求重新强校验
        _invalidateIdentityCache()
      }
      if (errData.error.code === 'ACCOUNT_NOT_FOUND') {
        _invalidateIdentityCache()
        const store = useAccountStore()
        if (store.currentLedgerUid === originalRequest?._boundLedgerUid) store.setCurrentAccount('')
      }
    } else {
      console.error('API Error:', errData || err.message)
    }
    return Promise.reject(err)
  }
)
export default api