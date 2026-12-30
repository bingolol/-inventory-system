import axios from 'axios'
import { useAccountStore, validLedgerRevision, knownLedgerState, validLedgerGrant } from '../stores/account'
import { useAuthStore } from '../stores/auth'
import { handleError } from '../utils/errorHandler'
import { redirectToLogin } from '../utils/authPath'
import { verifyConnection } from './instanceConnection'
const baseURL = import.meta.env.VITE_API_BASE_URL
  ? `${import.meta.env.VITE_API_BASE_URL}/api`
  : '/api'
const api = axios.create({
  baseURL,
  timeout: 10000
})
export { baseURL, handleError }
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

function _uiScopeChanged(config) {
  const scope = config?._scopedLedgerView
  if (!scope) return false
  const store = useAccountStore()
  const target=store.accounts.find(a=>String(a.id)===String(config._boundAccountId))
  const revision=validLedgerRevision(target?.lifecycle_revision)?target.lifecycle_revision:null
  const grant=validLedgerGrant(target?.membership_generation)?target.membership_generation:null
  return scope.selectionRevision !== store.selectionRevision
    || scope.sessionRevision !== useAuthStore().sessionRevision
    || config._boundInstanceId !== store.instanceId
    || target?.ledger_uid !== config._boundLedgerUid
    || revision !== config._boundLedgerRevision
    || grant !== config._boundLedgerGrant
}

function _lateLedgerResponse(config, response) {
  const scope = config._scopedLedgerView
  const method = config.method?.toUpperCase() || 'GET'
  const accountStore = useAccountStore()
  if (method !== 'GET' && method !== 'HEAD'
      && scope.sessionRevision === useAuthStore().sessionRevision
      && config._boundInstanceId === accountStore.instanceId) {
    const origin = scope.name ? `「${scope.name}」` : '原请求所选账本'
    const pending = response?.status === 202 || response?.data?._pending_confirm === true
    const message = pending
      ? `${origin}的请求等待确认。请重新选择原账本查看确认卡，不要重复提交。`
      : `${origin}的请求结果请到原账本核对。请重新选择原账本，不要重复提交。`
    accountStore.originalLedgerNotice = { message }
  }
  // 写请求可能已提交，不能冒充发送前取消。保留“需核对原次”的完成态，
  // 但不向新页面交付原响应数据、确认卡、服务端细节或可重试指令。
  if (method !== 'GET' && method !== 'HEAD') {
    const deferred = new Error('请到原账本核对这次操作')
    deferred.code = 'LEDGER_RESULT_REQUIRES_REVIEW'
    return deferred
  }
  return new axios.CanceledError('原账本响应已与当前视图隔离')
}

function _authSessionChanged(config) {
  return config?._boundAuthSession !== undefined
    && config._boundAuthSession !== useAuthStore().sessionRevision
}

function _sessionChangedError() {
  return { response: { data: { error: {
    code: 'AUTH_SESSION_CHANGED', message: '登录会话已切换。请重新选择原账本核对，旧请求不会在新会话自动执行。', action: 'none',
  } } } }
}

api.interceptors.request.use(async config => {
  config._boundAuthSession ??= useAuthStore().sessionRevision
  if (_authSessionChanged(config)) throw _sessionChangedError()
  const accountStore = useAccountStore()
  const accountPath = /^\/accounts\/(\d+)(?:\/|$)/.exec(config.url || '')
  const pathId = accountPath?.[1]
  config._boundAccountId ??= pathId || accountStore.currentAccountId
  const requestAccountId = String(config._boundAccountId || '')
  const targetAccount = () => pathId
    ? accountStore.accounts.find(item => String(item.id) === pathId)
    : accountStore.currentAccount
  config._boundLedgerUid ??= targetAccount()?.ledger_uid || ''
  // null 表示首次请求时尚未证实代际；重试不会将 null 换成新获取的revision。
  const observedRevision=()=>validLedgerRevision(targetAccount()?.lifecycle_revision)?targetAccount().lifecycle_revision:null
  if(config._boundLedgerRevision===undefined)config._boundLedgerRevision=observedRevision()
  const observedGrant=()=>validLedgerGrant(targetAccount()?.membership_generation)?targetAccount().membership_generation:null
  if(config._boundLedgerGrant===undefined)config._boundLedgerGrant=observedGrant()
  const selectionRevision = accountStore.selectionRevision
  const sessionRevision = config._boundAuthSession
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
  if (_authSessionChanged(config)) throw _sessionChangedError()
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
    delete config.headers['X-Ledger-Revision']
    delete config.headers['X-Ledger-Grant']
    delete config.headers['X-Operator']
    return config
  }
  const method = config.method?.toUpperCase() || 'GET'
  // GET /enums 是账本无关的全局枚举（后端 main.py 直读常量，不读账本），
  // 初始化/登录页无账本时也必须可用——不列进来会在拦截器里被本地拒绝，
  // 表现为「系统选项加载失败」且网络层看不到该请求。
  const PUBLIC_ENDPOINTS = ['GET /accounts', 'POST /accounts', 'GET /health', 'GET /enums']
  const isPublic = config.url?.startsWith('/auth/') || PUBLIC_ENDPOINTS.includes(`${method} ${config.url}`)
  const workspaceBackup=/^\/backup(?:\/|$)/.test(config.url || '')
  // Only the authenticated owner can revoke their grant at the server. Revocation
  // remains available even while that ledger is disabled or its selection changed.
  const pairingRevocation=method==='DELETE'&&/^\/mcp-access\/[0-9a-f]{32}$/.test(config.url||'')
  const isRead=method==='GET'||method==='HEAD'
  const lifecycleChange=method==='POST' && /^\/accounts\/\d+\/lifecycle$/.test(config.url || '')
  if (!isPublic && !workspaceBackup && !pairingRevocation) {
    const accountId = requestAccountId
    if (!accountId || !config._boundLedgerUid) {
      return Promise.reject({ response: { data: { error: {
        code: 'NO_ACCOUNT', message: '请重新选择账本；如果无法选择，请检查前端和后端是否为同一版本。', action: 'none'
      } } } })
    }
    if ((pathId || accountStore.currentAccountId) !== requestAccountId
        || targetAccount()?.ledger_uid !== config._boundLedgerUid
        || observedRevision() !== config._boundLedgerRevision
        || observedGrant() !== config._boundLedgerGrant
        || selectionRevision !== accountStore.selectionRevision
        || _uiScopeChanged(config)) {
      return Promise.reject({ response: { data: { error: {
        code: 'ACCOUNT_CHANGED', message: '该请求的账本已切换或更换，本次没有执行。请核对原业务后重新打开表单。', action: 'none'
      } } } })
    }
    if(!validLedgerGrant(config._boundLedgerGrant)){
      return Promise.reject({response:{data:{error:{code:'LEDGER_IDENTITY_MISMATCH',
        message:'当前登录的账本成员授权尚未核实，请重新发现账本后再操作。',action:'none'}}}})
    }
    if (!isRead) {
      // 新UI不假设旧服务的状态或代际；只有指定管理员生命周期端点可以变更只读账本。
      if (!validLedgerRevision(config._boundLedgerRevision) || !knownLedgerState(targetAccount()?.lifecycle_state)) {
        return Promise.reject({response:{data:{error:{code:'LEDGER_IDENTITY_MISMATCH',
          message:'账本生命周期尚未核实，本次没有执行。请重新读取账本状态。',action:'none'}}}})
      }
      if (targetAccount().lifecycle_state !== 'active' && !lifecycleChange) {
        return Promise.reject({response:{data:{error:{code:'LEDGER_READ_ONLY',
          message:'账本已停用或封存，只能查询。本次没有执行。',action:'none'}}}})
      }
    }
    config.headers['X-Account-ID'] = accountId
    config.headers['X-Ledger-UID'] = config._boundLedgerUid
    config.headers['X-Ledger-Grant']=config._boundLedgerGrant
    if(validLedgerRevision(config._boundLedgerRevision))config.headers['X-Ledger-Revision']=String(config._boundLedgerRevision)
    else delete config.headers['X-Ledger-Revision']
    config._scopedLedgerView ??= { selectionRevision, sessionRevision, name: targetAccount()?.name }
  } else {
    delete config.headers['X-Account-ID']
    delete config.headers['X-Ledger-UID']
    delete config.headers['X-Ledger-Revision']
    delete config.headers['X-Ledger-Grant']
  }
  if (!isPublic && !isRead) {
    config.headers['X-Operator'] = 'user'
  }
  // 令牌取本窗口的已登录会话。另一标签页写入共享 localStorage 时，
  // 不能替早已打开的表单更换成另一个会话的凭据。
  const token = useAuthStore().accessToken
  if (token) {
    config.headers['Authorization'] = `Bearer ${token}`
  } else {
    delete config.headers['Authorization']
  }
  return config
})
api.interceptors.response.use(
  res => {
    if (_uiScopeChanged(res.config)) throw _lateLedgerResponse(res.config, res)
    if (_authSessionChanged(res.config)) throw _sessionChangedError()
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
    if (_uiScopeChanged(originalRequest)) {
      if (err.response?.status === 401) {
        // 明确未执行且已切换：不启动续期或用另一位用户凭据重发。
        return Promise.reject({ response: { data: { error: {
          code: 'ACCOUNT_CHANGED', message: '原账本的请求已停止，请重新选择后再操作。', action: 'none'
        } } } })
      }
      return Promise.reject(_lateLedgerResponse(originalRequest, err.response))
    }
    if (_authSessionChanged(originalRequest)) return Promise.reject(_sessionChangedError())
    // 401 自动刷新 token（跳过认证相关请求自身）
    if (err.response?.status === 401 && originalRequest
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
        const data = await api.post('/auth/refresh', { refresh_token: refreshToken }, {
          _skipAuth: true, _boundAuthSession: originalRequest._boundAuthSession,
        })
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
        if (!_authSessionChanged(originalRequest)) {
          authStore.logout()
          redirectToLogin(window.location.pathname)
        }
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
      if (['LEDGER_IDENTITY_MISMATCH','LEDGER_READ_ONLY','ACCOUNT_ACCESS_DENIED'].includes(errData.error.code) && originalRequest?._boundLedgerUid) {
        _invalidateIdentityCache()
        useAccountStore().markLedgerAuthorityStale(originalRequest._boundLedgerUid,originalRequest._boundLedgerRevision,originalRequest._boundLedgerGrant)
        // 仅请求重新发现账本状态；绝不将旧业务写入自动重新发出。
        if(typeof window!=='undefined')window.dispatchEvent(new Event('ledger-authority-refresh'))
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