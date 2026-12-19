import { test, expect } from '@playwright/test'
import path from 'node:path'
import { loadIsolatedRuntime } from '../support/isolated-runtime'
import { createIsolatedApi } from '../support/isolated-api'

const runtime = loadIsolatedRuntime()
test.use({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 2 })

test('同一张未来采购单的到期确认和删除各自说清，不误触库存、凭证或删单', async ({ page }) => {
  const api = await createIsolatedApi(runtime, '实际订单弹出确认')
  try {
    const data = await api.get('/api/products')
    expect(data.ok()).toBeTruthy()
    const product = (await data.json()).items.find(item => item.track_inventory)
    const partner = await api.get('/api/suppliers')
    expect(partner.ok()).toBeTruthy()
    const supplier = (await partner.json()).items[0]
    const businessDate = new Date(Date.now() + 14 * 86400000).toISOString().slice(0, 10)
    const created = await api.post('/api/purchases/no-invoice', { data: {
      supplier_id: supplier.id, business_date: businessDate, payment_method: 'company', payment_status: 'unpaid', purpose: 'resale',
      items: [{ product_id: product.id, quantity: 1, unit_price: '90.00' }],
      evidence: '合成验收，不是实际业务', idempotency_key: 'desktop-density-suspended-purchase',
    } })
    expect(created.status(), await created.text()).toBe(200)
    const order = (await created.json()).data
    const verify = await api.get('/api/purchases/' + order.purchase_id)
    expect(verify.ok()).toBeTruthy()
    const snapshot = await verify.json()
    expect(snapshot.status).toBe('suspended')
    const writes = []
    page.on('request', req => {
      if (req.method() !== 'GET' && new URL(req.url()).pathname.startsWith('/api/purchases')) writes.push(req.method())
    })
    await page.goto('/supply-chain')
    const panel = page.getByRole('tabpanel', { name: '采购', exact: true })
    const query = panel.getByTestId('filter-bar')
    await query.getByPlaceholder(/单号|关键词/).fill(snapshot.order_no)
    const [search] = await Promise.all([
      page.waitForResponse(res => new URL(res.url()).pathname === '/api/purchases'
        && new URL(res.url()).searchParams.get('keyword') === snapshot.order_no),
      query.getByTestId('filter-search').click(),
    ])
    expect(search.ok()).toBeTruthy()
    expect((await search.json()).items.map(item => item.id)).toEqual([snapshot.id])
    // This order number is split into its two documented display segments in the table.
    const row = panel.getByRole('row').filter({ has: page.getByRole('button', { name: '到期确认', exact: true }) })
    await expect(row).toHaveCount(1)
    await expect(row).toContainText(businessDate)
    const popup = page.locator('.decision-review-popper:visible')
    await row.getByRole('button', { name: '到期确认', exact: true }).click()
    const info = popup.locator('.el-popconfirm__main')
    await expect(info).toContainText(snapshot.order_no)
    await expect(info).toContainText(`业务日期：${businessDate}。未到期不能确认。`)
    await expect(info).toHaveCSS('white-space', 'pre-line')
    await expect(info).toContainText('只入账一次')
    await popup.screenshot({ path: path.join(runtime.output_dir, 'purchase-temporarily-suspended-review.png'), animations: 'disabled' })
    await popup.getByRole('button', { name: '返回核对', exact: true }).click()
    await expect(popup).toHaveCount(0)
    await page.setViewportSize({ width: 1024, height: 768 })
    await page.emulateMedia({ colorScheme: 'dark', reducedMotion: 'reduce' })
    await row.getByRole('button', { name: '删除', exact: true }).click()
    await expect(popup.locator('.el-popconfirm__main')).toContainText(snapshot.order_no)
    await expect(popup.getByRole('button', { name: '删除此单', exact: true })).toBeInViewport()
    await popup.getByRole('button', { name: '保留单据', exact: true }).click()
    const left = await api.get('/api/purchases/' + order.purchase_id)
    expect(left.ok()).toBeTruthy()
    expect((await left.json()).status).toBe('suspended')
    expect(writes).toEqual([])
  } finally {
    await api.dispose()
  }
})
