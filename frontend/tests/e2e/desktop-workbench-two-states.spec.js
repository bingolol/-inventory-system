import { test, expect } from '@playwright/test'
import path from 'node:path'
import { loadIsolatedRuntime } from '../support/isolated-runtime'
import { createIsolatedApi } from '../support/isolated-api'
import { today } from '../../src/utils/date'

const runtime = loadIsolatedRuntime()
test.use({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 2 })

test('真实空账给正常入口，有待核领用时直达未确认事实，不代填或保存', async ({ page }) => {
  const api = await createIsolatedApi(runtime, '工作台空与待核对照')
  try {
    const name = '合成工作台清空账'
    const newBook = await api.post('/api/accounts', {
      data: { name, code: 'E2E-WORKBENCH-SCENES', type: 'company', taxpayer_type: 'small_scale', urban_tax_rate_tier: 'city' },
    })
    expect(newBook.ok()).toBeTruthy()
    const id = (await newBook.json()).id
    const headers = { 'X-Account-ID': String(id) }
    await page.goto('/')
    await page.locator('.side-acct .el-select').click()
    await page.getByRole('option', { name, exact: true }).click()
    const next = page.getByTestId('workbench-next')
    await expect(next.getByText('暂无待办理事项', { exact: true })).toBeVisible()
    await expect(next.getByRole('button', { name: '记一笔', exact: true })).toBeVisible()
    await page.screenshot({
      path: path.join(runtime.output_dir, 'desktop-workbench-verified-empty.png'),
      animations: 'disabled',
      style: '.user-dropdown-trigger { visibility: hidden !important; }',
    })
    await next.getByRole('button', { name: '记一笔', exact: true }).click()
    await expect(page).toHaveURL(/\/supply-chain$/)

    const created = await api.post('/api/products', {
      headers,
      data: { name: '合成维修领用样品', sku: 'E2E-WORKBENCH-FACT', unit: '个', track_inventory: true,
        purchase_price: 10, sale_price: 12, min_stock: 0, initial_stock: 0 },
    })
    expect(created.ok()).toBeTruthy()
    const product = await created.json()
    const seeded = await api.post('/api/business-facts', {
      headers, data: { as_of: today(), subject_type: 'product', subject_id: product.data?.id ?? product.id,
        fact_kind: 'usage', value: '在库', source_type: 'user_statement', source_detail: '合成样品待查实', confirmed: false },
    })
    expect(seeded.ok()).toBeTruthy()

    const writes = []
    page.on('request', r => {
      if (r.method() !== 'GET' && new URL(r.url()).pathname === '/api/business-facts') writes.push(r.method())
    })
    await page.goto('/')
    await expect(next.getByText('有一条领用记录需要你确认')).toBeVisible()
    await next.getByRole('button', { name: '核对这条记录', exact: true }).click()
    const facts = page.getByTestId('business-facts')
    await expect(facts.getByText('合成维修领用样品（E2E-WORKBENCH-FACT）', { exact: true })).toBeVisible()
    await expect(facts.getByLabel('事实状态值')).toHaveValue('')
    await expect(facts.getByLabel('事实状态值')).toBeFocused()
    await expect(facts.getByRole('button', { name: '确认并保存' })).toBeDisabled()
    const review = facts.locator('.fact-form-editing')
    await expect(review.getByRole('heading', { name: '这件商品是否已被领用？' })).toBeVisible()
    await expect(review.locator('.fact-effect p').nth(0)).toContainText('只更新领用状态，不改库存数量。')
    await expect(review.locator('.fact-effect p').nth(1)).toContainText('退出，保留待核状态。')
    await review.getByText('查看原始记录与依据', { exact: true }).click()
    await expect(review.getByText('依据：合成样品待查实', { exact: true })).toBeVisible()
    await review.getByText('查看原始记录与依据', { exact: true }).click()
    for (const [width, height, colorScheme] of [[1440, 900, 'light'], [1024, 768, 'dark'], [390, 900, 'light']]) {
      await page.setViewportSize({ width, height })
      await page.emulateMedia({ colorScheme, reducedMotion: 'reduce' })
      if (width < 500) await page.getByRole('button', { name: '折叠菜单', exact: true }).click()
      await review.scrollIntoViewIfNeeded()
      await review.getByRole('button', { name: '确认并保存', exact: true }).scrollIntoViewIfNeeded()
      const { x, width: w } = await review.boundingBox()
      expect(x).toBeGreaterThanOrEqual(0)
      expect(x + w).toBeLessThanOrEqual(width + 1)
      await expect(review.getByRole('button', { name: '确认并保存', exact: true })).toBeInViewport()
      await review.screenshot({
        path: path.join(runtime.output_dir, `usage-review-closeup-${width}-${colorScheme}.png`),
        animations: 'disabled',
      })
    }
    await review.getByRole('button', { name: '先不确认', exact: true }).click()
    expect(writes).toEqual([])
    // Fresh entry starts blank again, and the form still requires actual evidence and the checkbox.
    await facts.getByRole('button', { name: '去确认', exact: true }).click()
    await review.getByLabel('事实状态值').selectOption('在库')
    await review.getByLabel('事实来源与依据').fill('测试现场查验，样品确实在库')
    const save = review.getByRole('button', { name: '确认并保存', exact: true })
    await expect(save).toBeDisabled()
    await review.getByRole('checkbox').check()
    await expect(save).toBeEnabled()
    const [saved] = await Promise.all([
      page.waitForResponse(res => new URL(res.url()).pathname === '/api/business-facts'
        && res.request().method() === 'POST'),
      save.click(),
    ])
    expect(saved.ok()).toBeTruthy()
    await expect(review).toBeHidden()
    const loaded = await api.get('/api/business-facts?as_of=' + today(), { headers })
    expect(loaded.ok()).toBeTruthy()
    const readback = await loaded.json()
    expect(readback.confirmed).toEqual(expect.arrayContaining([
      expect.objectContaining({ subject_id: product.data?.id ?? product.id, value: '在库',
        source_detail: '测试现场查验，样品确实在库' }),
    ]))
    expect(writes).toEqual(['POST'])

    // Existing subpages: confirmed record, its original evidence, and query cutoff.
    await page.setViewportSize({ width: 1024, height: 768 })
    await page.emulateMedia({ colorScheme: 'dark' })
    await facts.getByText('查看已确认记录及其他操作', { exact: true }).click()
    const historical = facts.locator('.confirmed-records')
    await historical.locator('summary').first().click()
    await expect(historical.getByText('合成维修领用样品（E2E-WORKBENCH-FACT）', { exact: true })).toBeVisible()
    await historical.getByText('查看依据', { exact: true }).click()
    await expect(historical).toContainText('测试现场查验，样品确实在库')
    const asOf = facts.locator('.workbench-settings')
    await asOf.getByText('查看记录截至日期与来源说明', { exact: true }).click()
    await expect(asOf.getByLabel('事实核对截至日期')).toHaveValue(today())
    await Promise.all([
      page.waitForResponse(res => new URL(res.url()).pathname === '/api/business-facts' && res.request().method() === 'GET'),
      asOf.getByRole('button', { name: '刷新事实', exact: true }).click(),
    ])
    expect(writes).toEqual(['POST'])
  } finally {
    await api.dispose()
  }
})

test('工作台的利润展开与统计来源可逐项核对，不淹没下一步', async ({ page }) => {
  await page.setViewportSize({ width: 1024, height: 768 })
  await page.emulateMedia({ colorScheme: 'dark' })
  await page.goto('/')
  await expect(page.getByTestId('workbench-next').getByRole('heading', { name: '下一步' })).toBeVisible()
  const profit = page.locator('.metric-detail')
  await profit.getByText('查看利润明细', { exact: true }).focus()
  await page.keyboard.press('Enter')
  await expect(profit).toHaveAttribute('open', '')
  for (const label of ['收入', '成本', '费用', '毛利', '本月销售笔数']) {
    await expect(profit.getByText(label, { exact: true })).toBeVisible()
  }
  const sources = page.locator('.board-sources')
  await sources.getByText('查看统计口径与来源', { exact: true }).click()
  await expect(sources.locator('dl div')).toHaveCount(5)
  await expect(sources.getByText('账内应收账款、应付账款余额', { exact: true })).toBeVisible()
  await expect(sources.getByText('现有库存成本', { exact: true })).toBeVisible()
  await sources.screenshot({ path: path.join(runtime.output_dir, 'desktop-workbench-source-details.png'), animations: 'disabled' })
})
