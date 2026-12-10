// 所有接口由浏览器替代传输提供虚构数据，开发代理固定指向不可用地址。
import { chromium, expect } from '../../frontend/node_modules/@playwright/test/index.mjs'
import { spawn } from 'node:child_process'
import { createServer } from 'node:net'
import { mkdtemp, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = fileURLToPath(new URL('../../', import.meta.url))
const output = await mkdtemp(join(tmpdir(), 'inventory-connection-ui-'))
const reservation = createServer()
await new Promise(resolve => reservation.listen(0, '127.0.0.1', resolve))
const port = reservation.address().port
await new Promise(resolve => reservation.close(resolve))
const processHandle = spawn(process.execPath, ['node_modules/vite/bin/vite.js', '--host', '127.0.0.1', '--port', String(port), '--strictPort'], {
  cwd: join(root, 'frontend'), env: { ...process.env, E2E_BACKEND_URL: 'http://127.0.0.1:1' },
  windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'],
})
let log = ''
processHandle.stdout.on('data', chunk => { log += chunk })
processHandle.stderr.on('data', chunk => { log += chunk })
let browser
try {
  const origin = `http://127.0.0.1:${port}`
  await expect.poll(async () => {
    if (processHandle.exitCode !== null) throw new Error(log)
    try { return (await fetch(origin)).status } catch { return 0 }
  }, { timeout: 20000 }).toBe(200)
  browser = await chromium.launch({ headless: true })
  const page = await browser.newPage({ viewport: { width: 1366, height: 900 } })
  let instanceId = 'a'.repeat(64)
  const requests = []
  await page.route('**/api/**', async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    if (!path.startsWith('/api/')) return route.continue()
    requests.push({ path, method: request.method(), headers: request.headers() })
    let data = { items: [], total: 0 }
    if (path === '/api/health') data = { status: 'ok', identity: { protocol_version: 1, instance_id: instanceId, workspace_id: 'b'.repeat(64) } }
    else if (path === '/api/accounts') data = [{ id: 11, name: '样例甲', type: 'company' }, { id: 22, name: '样例乙', type: 'company' }]
    else if (path === '/api/auth/bootstrap-status') data = { has_users: true, has_active_admin: true, can_bootstrap: false }
    else if (path === '/api/auth/login') data = { access_token: 'test-only-token', refresh_token: 'test-only-refresh', account_id: 11, username: '样例用户', expires_in: 7200 }
    else if (path === '/api/auth/me') data = { username: '样例用户', account_id: 11 }
    await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(data) })
  })
  await page.goto(`${origin}/login?instance_id=${instanceId}`)
  await page.getByPlaceholder('用户名').fill('样例用户')
  await page.getByPlaceholder('密码', { exact: true }).fill('仅用于隔离测试')
  await page.getByRole('button', { name: /登\s*录/ }).click()
  await expect(page.getByText('请在左侧明确选择要操作的账本，选择后再开始处理业务。')).toBeVisible()
  await page.goto(`${origin}/logs`)
  await page.locator('.acct-sl').click()
  await page.getByRole('option', { name: '样例乙' }).click()
  await expect(page.getByRole('region', { name: '连接信息' })).toContainText('样例乙')
  await expect.poll(() => requests.some(request => request.path === '/api/logs'
    && request.headers['x-account-id'] === '22' && request.headers['x-instance-id'] === instanceId)).toBe(true)
  await page.keyboard.press('Escape')
  await page.screenshot({ path: join(output, 'selected-account.png'), fullPage: true })
  instanceId = 'c'.repeat(64)
  await page.reload()
  await expect(page.getByRole('region', { name: '连接信息' })).toContainText('实例不同')
  if (requests.some(request => request.method !== 'GET' && request.path !== '/api/auth/login')) {
    throw new Error('界面测试出现未授权的业务写请求')
  }
  await page.screenshot({ path: join(output, 'mismatched-instance.png'), fullPage: true })
  await page.getByRole('button', { name: '切换连接', exact: true }).click()
  await page.getByRole('button', { name: '重新连接并登录' }).click()
  await expect(page.getByPlaceholder('用户名')).toBeVisible()
  await expect(page.getByRole('region', { name: '连接信息' })).toContainText('cccccccccccc')
  console.log(JSON.stringify({ ok: true, output, checks: ['登录入口可用', '不自动选账本', '明确选择乙账本', '界面显示连接身份', '服务错配明确报错', '无业务写请求', '显式切换后重新登录'] }))
} finally {
  if (browser) await browser.close()
  processHandle.kill()
  await writeFile(join(output, 'dev-server.log'), log)
}
