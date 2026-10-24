import { test, expect } from '@playwright/test'
import { loadIsolatedRuntime } from '../support/isolated-runtime.js'
const runtime = loadIsolatedRuntime()

test('待办支持暂缓、刷新、可信来源展示与查询失败重试', async ({ page }) => {
  await page.goto('/')
  const token = await page.evaluate(() => localStorage.getItem('auth_access_token'))
  const base = { 'X-Instance-ID': runtime.identity.instance_id, 'X-Operator': 'user', Authorization: `Bearer ${token}` }
  const created = await page.request.post(`${runtime.backend_url}/api/accounts`, { headers: base,
    data: { name: '虚构待办网页公司', code: 'FICTIONAL-TODO-BROWSER', type: 'company' } })
  expect(created.status()).toBe(200)
  const headers = { ...base, 'X-Account-ID': String((await created.json()).id) }
  const uploaded = await page.request.post(`${runtime.backend_url}/api/intakes/upload`, { headers,
    multipart: { file: { name: '虚构待补事实.pdf', mimeType: 'application/pdf', buffer: Buffer.from('%PDF-fictional-todo-browser') } } })
  expect(uploaded.status()).toBe(200)
  const intakeId = (await uploaded.json()).id
  await page.reload()
  await page.locator('.side-acct .el-select').click()
  await page.getByRole('option', { name: '虚构待办网页公司', exact: true }).click()
  const panel = page.getByTestId('business-todos')
  const row = panel.locator(`[data-task-key="intake:${intakeId}"]`)
  await expect(row).toContainText('待确认')
  await expect(row).toContainText('期限：待核实')
  await row.getByRole('button', { name: '处理决定', exact: true }).click()
  await row.getByLabel('待办决定原因').fill('虚构资料待补充，不改变余额')
  await row.getByRole('button', { name: '暂缓处理', exact: true }).click()
  await expect(row).toContainText('暂缓处理')
  await page.reload()
  await expect(row).toContainText('暂缓处理')
  await row.getByText('查看来源及处理记录', { exact: true }).click()
  await expect(row).toContainText('虚构资料待补充，不改变余额')
  await panel.screenshot({ path: `${runtime.output_dir}/business-todos-deferred.png`, animations: 'disabled' })
  await page.route('**/api/business-todos?**', route => route.fulfill({ status: 503, contentType: 'application/json',
    body: JSON.stringify({ error: { code: 'TODO_QUERY_FAILED', message: '待办查询失败', action: 'retry', action_data: {}, data: {}, ai_instruction: '查询失败不是无待办' } }) }))
  await panel.getByRole('button', { name: '刷新待办', exact: true }).click()
  await expect(panel.getByRole('alert')).toContainText('待办查询失败')
  await expect(panel).not.toContainText('暂无未完成待办')
  await panel.screenshot({ path: `${runtime.output_dir}/business-todos-failed.png`, animations: 'disabled' })
  await page.unroute('**/api/business-todos?**')
  await panel.getByRole('button', { name: '刷新待办', exact: true }).click()
  await expect(row).toContainText('暂缓处理')
  await row.getByRole('button', { name: '处理决定', exact: true }).click()
  await row.getByLabel('待办决定原因').fill('虚构资料已补充，恢复核对')
  await row.getByRole('button', { name: '恢复处理', exact: true }).click()
  await expect(row.locator('.status-badge')).toHaveText('待确认')
  await row.getByRole('button', { name: '去核对', exact: true }).click()
  await expect(page).toHaveURL(/\/intake$/)
})
