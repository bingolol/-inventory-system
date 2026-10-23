import { chromium, request } from '@playwright/test'
import fs from 'node:fs'
import path from 'node:path'
import { loadIsolatedRuntime, assertTestHealth } from '../support/isolated-runtime.js'

export default async function globalSetup() {
  const runtime = loadIsolatedRuntime()
  const api = await request.newContext()
  let browser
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
    browser = await chromium.launch()
    const context = await browser.newContext()
    const page = await context.newPage()
    await page.goto(`${runtime.frontend_url}/login`)
    await page.evaluate(({ data, runtime }) => {
      localStorage.setItem('auth_access_token', data.access_token)
      localStorage.setItem('auth_refresh_token', data.refresh_token)
      localStorage.setItem('auth_username', data.username)
      localStorage.setItem('auth_account_id', String(data.account_id))
      localStorage.setItem('auth_expires_at', String(Date.now() + data.expires_in * 1000))
      localStorage.setItem('inventory_connection_identity', JSON.stringify(runtime.identity))
      localStorage.setItem('currentAccountInstanceId', runtime.identity.instance_id)
      localStorage.setItem('currentAccountId', String(runtime.account_id))
    }, { data, runtime: { ...runtime, password: undefined } })
    fs.mkdirSync(path.dirname(runtime.auth_state), { recursive: true })
    await context.storageState({ path: runtime.auth_state })
  } finally {
    await api.dispose()
    if (browser) await browser.close()
  }
}
