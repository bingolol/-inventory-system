const STORAGE_KEY = 'inventory_connection_identity'

// 最近一次核对到的服务版本：侧栏底部展示，供用户确认跑的是哪个构建。
// 与实例身份分开保存：版本变了不等于「换了实例」，不该拦请求。
let _lastVersion = null

export function lastKnownVersion() {
  return _lastVersion
}

export function verifyConnection(payload) {
  const identity = payload?.identity
  if (payload?.status !== 'ok' || ![1, 2].includes(identity?.protocol_version)
      || (identity.protocol_version === 2 && !/^[0-9a-f]{32}$/.test(identity.restore_epoch || ''))
    || !/^[a-f0-9]{64}$/.test(identity.instance_id)
    || !/^[a-f0-9]{64}$/.test(identity.workspace_id)) {
    throw new Error('服务没有提供有效实例身份，请检查启动的项目。')
  }
  if (payload?.version && typeof payload.version.version === 'string') {
    _lastVersion = payload.version
  }
  const requested = new URLSearchParams(window.location.search).get('instance_id')
  if (requested && requested !== identity.instance_id) {
    // 启动器在地址栏点名了实例：服务不是那个实例，说明连错了服务，必须停。
    throw new Error('服务与启动器指定的实例不同，已停止请求。请检查运行的项目。')
  }
  // 浏览器里存的旧身份只作提示，不作拦截依据。
  //
  // 这条记录是「上次连的是哪份数据」的快照，不是凭据：换装、换程序目录、
  // 重装升级都会让它过期，而数据可能一个字节都没变。拿它拦请求会把
  // 同一份账本误判成「另一个实例」，让用户卡在登录页且没有出路。
  // 真正的防护在后端 InstanceBindingMiddleware：写请求带着对不上的实例号
  // 会被 409 拒绝，所以这里直接更新记录、继续放行。
  const serialized = JSON.stringify({ protocol_version: identity.protocol_version,
    instance_id: identity.instance_id, workspace_id: identity.workspace_id })
  if (localStorage.getItem(STORAGE_KEY) !== serialized) {
    localStorage.setItem(STORAGE_KEY, serialized)
  }
  return identity
}

export function forgetConnection() {
  localStorage.removeItem(STORAGE_KEY)
}
