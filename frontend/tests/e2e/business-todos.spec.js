import { test, expect } from '@playwright/test'
import { loadIsolatedRuntime } from '../support/isolated-runtime.js'
const runtime = loadIsolatedRuntime()

const todoPanel = page => page.getByTestId('business-todos')
const todoRow = (panel, intakeId) => panel.locator(`[data-task-key="intake:${intakeId}"]`)
const todoStatus = row => row.locator('.todo-status').first()

async function openMissingFacts(panel) {
  await panel.locator('[data-todo-group="missing_facts"]')
    .getByRole('button', { name: '继续填写', exact: true }).click()
}

async function openDetails(details, title) {
  if (await details.getAttribute('open') === null) {
    await details.getByText(title, { exact: true }).click()
  }
}

async function openDeferred(panel) {
  const more = panel.locator('.workbench-more').filter({ hasText: '查看暂缓事项与更新设置' })
  await openDetails(more, '查看暂缓事项与更新设置')
  const deferred = more.locator('.workbench-deferred')
  await openDetails(deferred, /^已暂缓的事项/)
  await deferred.getByRole('button', { name: '查看事项', exact: true }).click()
}

async function refreshTodos(panel) {
  const more = panel.locator('.workbench-more').filter({ hasText: '查看暂缓事项与更新设置' })
  await openDetails(more, '查看暂缓事项与更新设置')
  const settings = more.locator('.workbench-settings')
  await openDetails(settings, '查看截至日期与更新设置')
  await settings.getByRole('button', { name: '刷新待办', exact: true }).click()
}

async function openEvidence(row) {
  await openDetails(row.locator('.todo-evidence'), '查看原始记录和处理历史')
}

test('待办分层认领：暂缓扛住内容漂移，已确认期限漂移后明确失效', async ({ page }) => {
  await page.goto('/')
  const token = await page.evaluate(() => localStorage.getItem('auth_access_token'))
  const base = { 'X-Instance-ID': runtime.identity.instance_id, 'X-Account-ID': String(runtime.account_id), 'X-Ledger-UID': runtime.ledger_uid,
    'X-Operator': 'user', Authorization: `Bearer ${token}` }
  const uploaded = await page.request.post(`${runtime.backend_url}/api/intakes/upload`, { headers: base,
    multipart: { file: { name: '虚构分层认领.pdf', mimeType: 'application/pdf', buffer: Buffer.from('%PDF-fictional-claim-layering') } } })
  expect(uploaded.status()).toBe(200)
  const intakeId = (await uploaded.json()).id
  const factsUrl = `${runtime.backend_url}/api/intakes/${intakeId}/business/facts`
  const saveFacts = async (changes, revision) => page.request.patch(factsUrl, { headers: base,
    data: { expected_revision: revision, changes } })
  expect((await saveFacts({ business_kind: 'purchase', purpose: 'materials', actual_date: '2026-09-28',
    delivery_completed: true }, 0)).status()).toBe(200)

  const task = async () => {
    const listing = await page.request.get(`${runtime.backend_url}/api/business-todos?as_of=2026-10-24`, { headers: base })
    expect(listing.status()).toBe(200)
    return (await listing.json()).items.find(row => row.key === `intake:${intakeId}`)
  }
  const panel = todoPanel(page)
  const row = todoRow(panel, intakeId)
  await page.reload()
  await openMissingFacts(panel)
  await expect(row).toContainText('待确认')

  const decisionWrites = []
  page.on('request', req => {
    if (req.method() === 'POST' && new URL(req.url()).pathname === '/api/business-todos/decision') decisionWrites.push(req.method())
  })
  await row.getByRole('button', { name: '处理决定', exact: true }).click()
  const deadline = row.locator('.deadline-review')
  await deadline.getByText('登记已核对的期限依据', { exact: true }).press('Enter')
  await expect(deadline.getByText(/不会申报、缴款或改账/)).toBeVisible()
  await expect(deadline.getByRole('button', { name: '保存期限依据' })).toBeDisabled()
  await deadline.getByLabel('凭证截止日期').fill('2026-10-26')
  await deadline.getByLabel('期限原始依据').fill('虚构期限通知第1页')
  await expect(deadline.getByRole('button', { name: '保存期限依据' })).toBeDisabled()
  await deadline.getByText('登记已核对的期限依据', { exact: true }).click()
  await expect(deadline.getByLabel('凭证截止日期')).toBeHidden()
  expect(decisionWrites).toEqual([])

  // 低后果：暂缓之后继续补事实，决定必须还在（#74 的原始故障形态）
  let current = await task()
  expect((await page.request.post(`${runtime.backend_url}/api/business-todos/decision`, { headers: base,
    data: { key: current.key, as_of: '2026-10-24', expected_fingerprint: current.fingerprint,
      expected_revision: current.decision_revision, action: 'defer', reason: '虚构：等资料回话' } })).status()).toBe(200)
  expect((await saveFacts({ description: '虚构：供应商回话后再核' }, 1)).status()).toBe(200)
  await page.reload()
  await openDeferred(panel)
  await expect(todoStatus(row)).toHaveText('暂缓处理')
  await expect(row).not.toContainText('该决定因内容变化失效')

  // 高后果：已确认的缴款期限在内容漂移后必须失效并可见，不能被一起放宽
  current = await task()
  expect((await page.request.post(`${runtime.backend_url}/api/business-todos/decision`, { headers: base,
    data: { key: current.key, as_of: '2026-10-24', expected_fingerprint: current.fingerprint,
      expected_revision: current.decision_revision, action: 'resume', reason: '虚构：恢复后确认期限' } })).status()).toBe(200)
  current = await task()
  expect((await page.request.post(`${runtime.backend_url}/api/business-todos/decision`, { headers: base,
    data: { key: current.key, as_of: '2026-10-24', expected_fingerprint: current.fingerprint,
      expected_revision: current.decision_revision, action: 'set_deadline', reason: '虚构：按通知核对期限',
      deadline: { due_on: '2026-10-26', source: '虚构缴款通知第1页；用户明确确认', confirmed: true,
        tax_kind: current.tax_kind, period_start: current.period_start, period_end: current.period_end,
        taxpayer_type: current.taxpayer_identity.type } } })).status()).toBe(200)
  await page.reload()
  await openMissingFacts(panel)
  await expect(row).toContainText('2026-10-26')
  expect((await saveFacts({ description: '虚构：补一句说明，金额与期限未变' }, 2)).status()).toBe(200)
  await page.reload()
  await openMissingFacts(panel)
  await openEvidence(row)
  await expect(row.getByRole('alert')).toContainText('该决定因内容变化失效')
  await openEvidence(row)
  await expect(row.getByText('期限尚未核实。', { exact: true })).toBeVisible()
  await page.getByTestId('business-todos').screenshot({ path: `${runtime.output_dir}/business-todos-stale.png`, animations: 'disabled' })
})

test('待办支持暂缓、刷新、可信来源展示与查询失败重试', async ({ page }) => {
  await page.goto('/')
  const token = await page.evaluate(() => localStorage.getItem('auth_access_token'))
  const base = { 'X-Instance-ID': runtime.identity.instance_id, 'X-Operator': 'user', Authorization: `Bearer ${token}` }
  const created = await page.request.post(`${runtime.backend_url}/api/accounts`, { headers: base,
    data: { name: '虚构待办网页公司', code: 'FICTIONAL-TODO-BROWSER', type: 'company', taxpayer_type: 'small_scale', urban_tax_rate_tier: 'city' } })
  expect(created.status()).toBe(200)
  const book = await created.json()
  const headers = { ...base, 'X-Account-ID': String(book.id), 'X-Ledger-UID': book.ledger_uid }
  const uploaded = await page.request.post(`${runtime.backend_url}/api/intakes/upload`, { headers,
    multipart: { file: { name: '虚构待补事实.pdf', mimeType: 'application/pdf', buffer: Buffer.from('%PDF-fictional-todo-browser') } } })
  expect(uploaded.status()).toBe(200)
  const intakeId = (await uploaded.json()).id
  await page.reload()
  await page.locator('.side-acct .el-select').click()
  await page.getByRole('option', { name: '虚构待办网页公司', exact: true }).click()
  const panel = todoPanel(page)
  const row = todoRow(panel, intakeId)
  await openMissingFacts(panel)
  await expect(row).toContainText('待确认')
  await openEvidence(row)
  await expect(row.getByText('期限尚未核实。', { exact: true })).toBeVisible()
  await row.getByRole('button', { name: '处理决定', exact: true }).click()
  await row.getByLabel('待办决定原因').fill('虚构资料待补充，不改变余额')
  await row.getByRole('button', { name: '暂缓处理', exact: true }).click()
  await openDeferred(panel)
  await expect(todoStatus(row)).toHaveText('暂缓处理')
  await page.reload()
  await openDeferred(panel)
  await expect(todoStatus(row)).toHaveText('暂缓处理')
  await openEvidence(row)
  await expect(row).toContainText('虚构资料待补充，不改变余额')
  await panel.screenshot({ path: `${runtime.output_dir}/business-todos-deferred.png`, animations: 'disabled' })
  await page.route('**/api/business-todos?**', route => route.fulfill({ status: 503, contentType: 'application/json',
    body: JSON.stringify({ error: { code: 'TODO_QUERY_FAILED', message: '待办查询失败', action: 'retry', action_data: {}, data: {}, ai_instruction: '查询失败不是无待办' } }) }))
  await refreshTodos(panel)
  await expect(panel.getByRole('alert')).toContainText('待办查询失败')
  await expect(panel).not.toContainText('暂无待处理事项')
  await panel.screenshot({ path: `${runtime.output_dir}/business-todos-failed.png`, animations: 'disabled' })
  await page.unroute('**/api/business-todos?**')
  await panel.getByRole('alert').getByRole('button', { name: '刷新待办', exact: true }).click()
  await expect(todoStatus(row)).toHaveText('暂缓处理')
  await row.getByRole('button', { name: '处理决定', exact: true }).click()
  await row.getByLabel('待办决定原因').fill('虚构资料已补充，恢复核对')
  await row.getByRole('button', { name: '恢复处理', exact: true }).click()
  await openMissingFacts(panel)
  await expect(todoStatus(row)).toHaveText('待确认')
  await row.getByRole('button', { name: '继续填写', exact: true }).click()
  await expect(page).toHaveURL(url => url.pathname === '/intake')
  await expect(page.locator('.business-confirmation')).toContainText('虚构待补事实.pdf')
})

test('填写期间内容有变化：先问一次，不确认不落库，确认后才落库', async ({ page }) => {
  await page.goto('/')
  const token = await page.evaluate(() => localStorage.getItem('auth_access_token'))
  const headers = { 'X-Instance-ID': runtime.identity.instance_id, 'X-Account-ID': String(runtime.account_id), 'X-Ledger-UID': runtime.ledger_uid,
    'X-Operator': 'user', Authorization: `Bearer ${token}` }
  const uploaded = await page.request.post(`${runtime.backend_url}/api/intakes/upload`, { headers,
    multipart: { file: { name: '虚构确认闸门.pdf', mimeType: 'application/pdf', buffer: Buffer.from('%PDF-fictional-confirm-gate') } } })
  expect(uploaded.status()).toBe(200)
  const intakeId = (await uploaded.json()).id
  const panel = todoPanel(page)
  const row = todoRow(panel, intakeId)
  await page.reload()
  await openMissingFacts(panel)
  await expect(todoStatus(row)).toHaveText('待确认')

  await row.getByRole('button', { name: '处理决定', exact: true }).click()
  await row.getByLabel('待办决定原因').fill('虚构：按旧内容写的理由')
  const patched = await page.request.patch(`${runtime.backend_url}/api/intakes/${intakeId}/business/facts`, {
    headers, data: { expected_revision: 0, changes: { description: '虚构：补一句说明，内容有变' } } })
  expect(patched.status()).toBe(200)
  await refreshTodos(panel)
  await expect(todoStatus(row)).toHaveText('待确认')

  const gate = page.locator('.el-message-box')
  await row.getByRole('button', { name: '暂缓处理', exact: true }).click()
  await expect(gate).toBeVisible()
  await expect(gate).toContainText('待办内容有变化')
  await expect(gate).toContainText('虚构：按旧内容写的理由')
  await gate.getByRole('button', { name: '先不提交', exact: true }).click()
  await expect(gate).toBeHidden()
  await expect(row.getByLabel('待办决定原因')).toHaveValue('虚构：按旧内容写的理由')
  await expect(todoStatus(row)).toHaveText('待确认')

  await row.getByRole('button', { name: '暂缓处理', exact: true }).click()
  await expect(gate).toBeVisible()
  await gate.getByRole('button', { name: '仍然适用，提交', exact: true }).click()
  await openDeferred(panel)
  await expect(todoStatus(row)).toHaveText('暂缓处理')
  await page.reload()
  await openDeferred(panel)
  await expect(todoStatus(row)).toHaveText('暂缓处理')
  await panel.screenshot({ path: `${runtime.output_dir}/business-todos-confirm.png`, animations: 'disabled' })
})

test('待办直达：点主按钮打开对应记录而不是列表顶部', async ({ page }) => {
  await page.goto('/')
  const token = await page.evaluate(() => localStorage.getItem('auth_access_token'))
  const headers = { 'X-Instance-ID': runtime.identity.instance_id, 'X-Account-ID': String(runtime.account_id), 'X-Ledger-UID': runtime.ledger_uid,
    'X-Operator': 'user', Authorization: 'Bearer ' + token }
  const uploaded = await page.request.post(`${runtime.backend_url}/api/intakes/upload`, { headers,
    multipart: { file: { name: '虚构直达样例.pdf', mimeType: 'application/pdf', buffer: Buffer.from('%PDF-direct-jump') } } })
  expect(uploaded.status()).toBe(200)
  const intakeId = (await uploaded.json()).id
  await page.reload()

  const panel = todoPanel(page)
  const row = todoRow(panel, intakeId)
  await openMissingFacts(panel)
  await expect(row).toContainText('待确认')
  await row.getByRole('button', { name: '继续填写', exact: true }).click()
  await expect(page).toHaveURL(url => url.pathname === '/intake')
  await expect(page.locator('.el-drawer__header')).toContainText('确认业务与入账')
  await expect(page.locator('.business-confirmation')).toContainText('虚构直达样例.pdf')
})

test('待办 route 不会落到不存在的页面', async ({ page }) => {
  await page.goto('/')
  const token = await page.evaluate(() => localStorage.getItem('auth_access_token'))
  const headers = { 'X-Instance-ID': runtime.identity.instance_id, 'X-Account-ID': String(runtime.account_id), 'X-Ledger-UID': runtime.ledger_uid,
    'X-Operator': 'user', Authorization: 'Bearer ' + token }
  // 先造一条 intake 待办，保证清单非空；再对全量 items 的 route 逐条验前端可达
  const uploaded = await page.request.post(`${runtime.backend_url}/api/intakes/upload`, { headers,
    multipart: { file: { name: '虚构route巡检.pdf', mimeType: 'application/pdf', buffer: Buffer.from('%PDF-route-health') } } })
  expect(uploaded.status()).toBe(200)
  const listing = await page.request.get(`${runtime.backend_url}/api/business-todos?as_of=2026-10-24`, { headers })
  expect(listing.status()).toBe(200)
  const items = (await listing.json()).items
  expect(items.length).toBeGreaterThan(0)
  for (const item of items) {
    const path = item.route.split('?')[0]
    const response = await page.request.get(`${runtime.frontend_url}${path}`)
    expect(response.status(), `待办 ${item.key} 的 route ${item.route} 打不开`).toBeLessThan(400)
  }
})
