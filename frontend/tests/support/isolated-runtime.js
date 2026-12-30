import fs from 'node:fs'
import path from 'node:path'
import { createHash } from 'node:crypto'

export function loadIsolatedRuntime({ required = true } = {}) {
  const filename = process.env.INVENTORY_E2E_MANIFEST
  if (!filename && !required) return null
  if (!filename) throw new Error('缺少隔离运行清单，请通过独立浏览器测试启动器运行。')
  const runtime = JSON.parse(fs.readFileSync(filename, 'utf8'))
  const root = fs.realpathSync(runtime.workspace)
  const within = target => {
    const relative = path.relative(root, path.resolve(target))
    return relative && !relative.startsWith('..') && !path.isAbsolute(relative)
  }
  const marker = JSON.parse(fs.readFileSync(path.join(root, '.inventory-test-workspace.json'), 'utf8'))
  if (runtime.version !== 1 || !/^[a-f0-9]{32}$/.test(runtime.run_id)
    || marker.run_id !== runtime.run_id || path.resolve(marker.root) !== root
    || !within(filename) || !within(runtime.auth_state) || !within(runtime.output_dir)
    || !/^[a-f0-9]{64}$/.test(runtime.identity?.instance_id)
    || !/^[a-f0-9]{64}$/.test(runtime.identity?.workspace_id)
    || ![1,2].includes(runtime.identity?.protocol_version)
    || (runtime.identity.protocol_version===2 &&
      (!/^[a-f0-9]{32}$/.test(runtime.identity.restore_epoch||'') ||
       createHash('sha256').update(runtime.identity.workspace_id+':'+runtime.identity.restore_epoch,'ascii').digest('hex')!==runtime.identity.instance_id))) {
    throw new Error('隔离运行清单与自有测试工作区不匹配，拒绝启动。')
  }
  for (const endpoint of [runtime.backend_url, runtime.frontend_url]) {
    const url = new URL(endpoint)
    if (url.protocol !== 'http:' || url.hostname !== '127.0.0.1' || !url.port
      || ['8000', '8001', '5173'].includes(url.port) || url.pathname !== '/'
      || url.username || url.password || url.search || url.hash) {
      throw new Error('测试服务必须使用独占的本机随机端口，不能使用业务端口。')
    }
  }
  if (runtime.backend_url === runtime.frontend_url) throw new Error('测试前后端必须使用不同端口。')
  return runtime
}

export function assertTestHealth(runtime, payload) {
  if (payload?.status !== 'ok' || payload.test_run_id !== runtime.run_id
    || payload.identity?.instance_id !== runtime.identity.instance_id
    || payload.identity?.workspace_id !== runtime.identity.workspace_id
    || payload.identity?.protocol_version !== runtime.identity.protocol_version
    || payload.identity?.restore_epoch !== runtime.identity.restore_epoch) {
    throw new Error('服务缺少本次隔离身份或实例不匹配，拒绝登录及业务写入。')
  }
}
