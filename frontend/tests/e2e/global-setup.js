import { request } from '@playwright/test'
import fs from 'node:fs'
import path from 'node:path'
import { loadIsolatedRuntime, assertTestHealth } from '../support/isolated-runtime.js'
import { ensurePaginationRows } from '../support/pagination-seed.js'

export default async function globalSetup() {
  const runtime = loadIsolatedRuntime()
  const api = await request.newContext()
  try {
    // 先证明后端和前端代理均属于本次测试，再允许首次登录写入。
    for (const endpoint of [runtime.backend_url, runtime.frontend_url]) {
      const response = await api.get(`${endpoint}/api/health`)
      if (!response.ok()) throw new Error('测试服务身份接口不可用，拒绝登录。')
      assertTestHealth(runtime, await response.json())
    }
    const login = await api.post(`${runtime.backend_url}/api/auth/login`, {
      headers: { 'X-Instance-ID': runtime.identity.instance_id, 'X-Operator': 'user' },
      data: { username: runtime.username, password: runtime.password },
    })
    if (!login.ok()) throw new Error(`测试用户登录失败：${login.status()} ${await login.text()}`)
    const data = await login.json()
    // 直接生成隔离浏览器存储，不运行登录页，避免其异步初始化清空预选测试账本。
    // 键集合对齐真实登录的持久化状态（stores/auth.js _persist）：auth_role 存纯字符串，
    // 管理维护页的备份/用户 tab 靠它在启动时判定 isAdmin，会话内没有补拉角色的路径。
    const storage = {
      auth_access_token: data.access_token, auth_refresh_token: data.refresh_token,
      auth_username: data.username, auth_account_id: String(data.account_id),
      auth_expires_at: String(Date.now() + data.expires_in * 1000),
      auth_role: data.role || '',
      inventory_connection_identity: JSON.stringify(runtime.identity),
      currentAccountInstanceId: runtime.identity.instance_id,
      currentAccountId: String(runtime.account_id),
      currentLedgerUid: runtime.ledger_uid,
    }
    fs.mkdirSync(path.dirname(runtime.auth_state), { recursive: true })
    fs.writeFileSync(runtime.auth_state, JSON.stringify({ cookies: [], origins: [{
      origin: new URL(runtime.frontend_url).origin,
      localStorage: Object.entries(storage).map(([name, value]) => ({ name, value })),
    }] }))
    // 令牌落盘后才能用 createIsolatedApi 造数：把六类列表补到能翻页（幂等，按域多次进入只读列表）
    await ensurePaginationRows()
  } finally {
    await api.dispose()
  }
}
