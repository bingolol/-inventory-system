import { test, expect } from '@playwright/test'
import path from 'node:path'
import { loadIsolatedRuntime } from '../support/isolated-runtime'
import { createIsolatedApi } from '../support/isolated-api'

const runtime = loadIsolatedRuntime()
const proof = (page, name) => page.screenshot({
  path: path.join(runtime.output_dir, name + '.png'),
  animations: 'disabled',
  style: '.user-dropdown-trigger { visibility: hidden !important; }',
})
test.use({ viewport: { width: 1440, height: 900 } })

test('收件原件加载失败可重试；票面保存和改备注不是入账', async ({ page }) => {
  await page.goto('/intake')
  const file = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aC1sAAAAASUVORK5CYII=', 'base64')
  await page.locator('.intake-container input[type=file]').setInputFiles({
    name: '虚构上传原件.png', mimeType: 'image/png', buffer: file,
  })
  const row = page.getByRole('row').filter({ hasText: '虚构上传原件.png' })
  await expect(row.getByText('待补全', { exact: true })).toBeVisible()
  const documentRoute = '**/api/intakes/*/file'
  await page.route(documentRoute, route => route.fulfill({ status: 503, body: 'isolated failure' }))
  await row.getByRole('button', { name: '原件', exact: true }).click()
  const preview = page.getByRole('dialog', { name: '原件预览' })
  await expect(preview.getByRole('alert')).toContainText('原件没有读到')
  await expect(preview.locator('iframe')).toHaveCount(0)
  await page.unroute(documentRoute)
  const read = page.waitForResponse(r => /\/api\/intakes\/\d+\/file$/.test(new URL(r.url()).pathname) && r.ok())
  await preview.getByRole('button', { name: '重新加载', exact: true }).click()
  await read
  await expect(preview.locator('iframe[title="上传的原件"]')).toHaveAttribute('src', /^blob:/)
  await expect(preview.getByText('虚构上传原件.png', { exact: true })).toBeVisible()
  await preview.locator('.el-dialog__headerbtn').click()

  await row.getByRole('button', { name: '补全', exact: true }).click()
  const face = page.getByRole('dialog', { name: '补全票面信息' })
  await expect(face.getByTestId('intake-draft-next')).toContainText('这里只更新草稿')
  await expect(face.getByRole('button', { name: '保存', exact: true })).toBeVisible()
  await proof(page, 'desktop-intake-draft')
  await face.getByRole('button', { name: '取消', exact: true }).click()
  await row.getByRole('button', { name: '更正备注', exact: true }).click()
  const note = page.getByRole('dialog', { name: '更正备注' })
  await expect(note.getByTestId('intake-note-next')).toContainText('不改原件和金额')
  await expect(note.getByTestId('intake-note-reason')).toBeVisible()
  await note.getByRole('button', { name: '取消', exact: true }).click()
  await expect(row.getByText('待补全', { exact: true })).toBeVisible()
})

test('税务警告要解析再导入，打开原状态不能直接确认导入', async ({ page }) => {
  await page.goto('/report-filling')
  await page.getByRole('tab', { name: /^警告工作台/ }).click()
  await page.getByRole('button', { name: '导入税务网页警告', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '导入税务网页警告' })
  await expect(dialog.getByTestId('warning-import-next')).toContainText('先粘贴原警告并解析')
  await expect(dialog.getByRole('button', { name: '确认导入', exact: true })).toBeDisabled()
  await proof(page, 'desktop-report-warning-import')
})

test('账本新建、历史资格与事实行是三级分开的表单，不在界面猜填值', async ({ page }) => {
  await page.goto('/')
  await page.getByRole('button', { name: '新建账本', exact: true }).click()
  const create = page.getByRole('dialog', { name: '新建账本', exact: true })
  await expect(create.getByTestId('book-create-next')).toContainText('不是切换已有账本')
  await create.getByRole('button', { name: '取消', exact: true }).click()

  await page.getByRole('button', { name: '期间资格资料（小型微利）', exact: true }).click()
  const periods = page.getByRole('dialog', { name: '期间资格资料（小型微利）', exact: true })
  await expect(periods.getByText('先选事实所属期和表单口径，再核对应原件')).toBeVisible()
  await periods.getByRole('button', { name: '新增事实行', exact: true }).click()
  const fact = page.getByRole('dialog', { name: '新增资格事实行' })
  await expect(fact.getByTestId('qualification-fact-next')).toContainText('不要用零代替缺项')
  await fact.getByRole('button', { name: '取消', exact: true }).click()
  await expect(periods).toBeVisible()
  await proof(page, 'desktop-qualification-period')
})

test('删除期间资格资料按所属期与来源拆行，保留后仍读到同一条事实', async ({ page }) => {
  const api = await createIsolatedApi(runtime, '期间资格删除确认')
  const endpoint = `/api/accounts/${runtime.account_id}/qualification-facts`
  const filename = '合成季度资格核对来源及经营岗位说明.pdf'
  try {
    const created = await api.post(endpoint, { data: {
      caliber: 'prepayment', year: 2024, quarter: 2, employee_count: 3,
      source_file: filename, source_location: '原表第 6 页', verify_status: 'pending_review',
    } })
    expect(created.ok(), await created.text()).toBeTruthy()
    const record = await created.json()

    const deletes = []
    page.on('request', req => {
      if (req.method() === 'DELETE' && new URL(req.url()).pathname.startsWith(endpoint)) deletes.push(req.url())
    })
    await page.goto('/')
    await page.getByRole('button', { name: '期间资格资料（小型微利）', exact: true }).click()
    const periods = page.getByRole('dialog', { name: '期间资格资料（小型微利）', exact: true })
    const fact = periods.getByRole('row').filter({ hasText: filename })
    await fact.getByRole('button', { name: '删除', exact: true }).click()
    const choice = page.getByRole('dialog', { name: '删除这条期间资格资料？' })
    const copy = choice.locator('.el-message-box__message p')
    await expect(copy).toHaveCSS('white-space', 'pre-line')
    const lines = (await copy.textContent()).split('\n')
    expect(lines.find(line => line.includes('所属期'))).toContain('2024 Q2')
    expect(lines).toContain(`来源：${filename} · 原表第 6 页`)
    expect(lines).toContain('仅删除账本里的这条资格资料，不删除原文件或凭证。')
    await choice.getByRole('button', { name: '保留资料', exact: true }).click()
    await expect(choice).toBeHidden()
    await expect(fact).toContainText('2024 Q2')
    expect(deletes).toEqual([])
    const listing = await api.get(endpoint)
    expect(listing.ok(), await listing.text()).toBeTruthy()
    const payload = await listing.json()
    const items = Array.isArray(payload) ? payload : payload.items
    expect(items.find(item => item.id === record.id)).toMatchObject({ source_file: filename, employee_count: 3 })
  } finally {
    await api.dispose()
  }
})

test('已在账发票的编辑不是红冲入口，选项维持真实金额输入模式', async ({ page }) => {
  await page.goto('/invoices')
  const invoice = page.getByRole('row').filter({ hasText: /E2E-PAGE-OUT-/ }).first()
  await expect(invoice).toBeVisible()
  const direct = invoice.getByRole('button', { name: '编辑', exact: true })
  if (!await direct.count()) {
    await invoice.getByRole('button', { name: '更多操作', exact: true }).click()
    await page.getByRole('menuitem', { name: '编辑', exact: true }).click()
  } else {
    await direct.click()
  }
  const edit = page.getByRole('dialog', { name: '编辑发票', exact: true })
  await expect(edit.getByTestId('invoice-data-next')).toContainText('专用红字入口')
  await expect(edit.getByText('金额录入方式', { exact: true })).toBeVisible()
  await expect(edit.getByRole('button', { name: '保存', exact: true })).toBeVisible()
})
