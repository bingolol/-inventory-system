const STORAGE_KEY = 'inventory_connection_identity'

// 最近一次核对到的服务版本：侧栏底部展示，供用户确认跑的是哪个构建。
// 与实例身份分开保存：版本变了不等于「换了实例」，不该拦请求。
let _lastVersion = null

export function lastKnownVersion() {
  return _lastVersion
}

export function verifyConnection(payload) {
  const identity = payload?.identity
  if (payload?.status !== 'ok' || identity?.protocol_version !== 1
    || !/^[a-f0-9]{64}$/.test(identity.instance_id)
    || !/^[a-f0-9]{64}$/.test(identity.workspace_id)) {
    throw new Error('服务没有提供有效实例身份，请检查启动的项目。')
  }
  if (payload?.version && typeof payload.version.version === 'string') {
    _lastVersion = payload.version
  }
  const requested = new URLSearchParams(window.location.search).get('instance_id')
  if (requested && requested !== identity.instance_id) {
    throw new Error('服务与启动器指定的实例不同，已停止请求。请检查运行的项目。')
  }
  const serialized = JSON.stringify({ protocol_version: identity.protocol_version,
    instance_id: identity.instance_id, workspace_id: identity.workspace_id })
  const previous = localStorage.getItem(STORAGE_KEY)
  if (previous && previous !== serialized) {
    throw new Error('当前服务与已确认的实例不同，已停止请求。请核对后切换连接。')
  }
  localStorage.setItem(STORAGE_KEY, serialized)
  return identity
}

export function forgetConnection() {
  localStorage.removeItem(STORAGE_KEY)
}
