const STORAGE_KEY = 'inventory_connection_identity'

export function verifyConnection(payload) {
  const identity = payload?.identity
  if (payload?.status !== 'ok' || identity?.protocol_version !== 1
    || !/^[a-f0-9]{64}$/.test(identity.instance_id)
    || !/^[a-f0-9]{64}$/.test(identity.workspace_id)) {
    throw new Error('服务没有提供有效实例身份，请检查启动的项目。')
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
