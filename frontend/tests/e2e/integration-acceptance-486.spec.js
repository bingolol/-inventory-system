import { expect, test } from '@playwright/test'
import { createIsolatedApi } from '../support/isolated-api.js'
import { loadIsolatedRuntime } from '../support/isolated-runtime.js'

const runtime = loadIsolatedRuntime()

function entityId(body) {
  if (!body || typeof body !== 'object') return null
  if (body.entity_id != null) return body.entity_id
  if (body.id != null) return body.id
  for (const node of [body.entity, body.data]) {
    if (node && typeof node === 'object') {
      if (node.entity_id != null) return node.entity_id
      if (node.id != null) return node.id
    }
  }
  return null
}

// 覆盖范围：本 e2e 只驱动网页；助手真实层由
// tests/integration/test_integration_acceptance_486.py::TestAssistantRealStdioProcess
// 走真实 MCP stdio 进程验收，助手聊天界面本身未人工操作。
test('486 集成验收：取消失败提示指向原单与处理入口，报表页放行条件已启用月结阻断', async ({ page }) => {
  const api = await createIsolatedApi(runtime, '486 集成验收')
  const accountName = '486 集成验收账本'
  async function data(response) {
    expect(response.ok(), await response.text()).toBeTruthy()
    return response.json()
  }
  try {
    const account = await data(await api.post('/api/accounts', { data: {
      name: accountName, code: 'E2E-INTEGRATION-486', type: 'company',
      taxpayer_type: 'small_scale', urban_tax_rate_tier: 'city',
    } }))
    const headers = { 'X-Account-ID': String(account.id) }

    const product = await data(await api.post('/api/products', { headers, data: {
      min_stock: 0, initial_stock: 0, name: '486验收商品', sku: 'E2E-486-P',
      unit: '件', purchase_price: 5, sale_price: 101, track_inventory: true, category: '测试',
    } }))
    const productId = entityId(product)
    const customer = await data(await api.post('/api/customers', { headers, data: {
      name: '486验收客户', contact: '测试', phone: '13800000486',
      confirm_duplicate_name: true,
    } }))
    const customerId = entityId(customer)
    const bank = await data(await api.post('/api/bank-accounts', { headers, data: {
      bank_name: '486验收银行', account_number: 'ACC-E2E-486', balance: 0,
    } }))
    const bankId = entityId(bank)
    await data(await api.post('/api/opening-balances', { headers, data: {
      date: '2026-01-01', cash_balance: '0', bank_balance: '0', accounts_receivable: '0',
      inventory_value: '100', fixed_assets_original: '0', accumulated_depreciation: '0',
      intangible_assets_original: '0', accumulated_amortization: '0', accounts_payable: '0',
      tax_payable: '0', long_term_borrowings: '0', paid_in_capital: '100',
      retained_earnings: '0', force: false,
      items: [{ product_id: productId, quantity: 20, unit_cost: '5.00' }],
    } }))

    // 单据 A：销售 1 件 202 元 + 有效收款 202 元 → 取消被拒并指向收款原单
    const saleA = await data(await api.post('/api/sales/no-invoice', { headers, data: {
      customer_id: customerId, business_date: '2026-06-10', payment_status: 'unpaid',
      items: [{ product_id: productId, quantity: 1, gross_unit_price: '202.00' }],
      idempotency_key: `e2e-486-a-${runtime.run_id}`,
      evidence: '手写收据',
    } }))
    const saleAId = saleA.data.sale_id
    const receipt = await data(await api.post('/api/receipts', { headers, data: {
      receipt_type: 'sale', related_entity_type: 'sale_order', related_entity_id: saleAId,
      amount: '202.00', receipt_method: 'company', receipt_date: '2026-06-20T00:00:00',
      bank_account_id: bankId,
    } }))
    const receiptId = entityId(receipt)
    expect(receiptId).toBeTruthy()

    // 单据 B：销售 2 件 + 部分退货 1 件 → 整单取消被拒并指向退货记录
    const saleB = await data(await api.post('/api/sales/no-invoice', { headers, data: {
      customer_id: customerId, business_date: '2026-06-11', payment_status: 'unpaid',
      items: [{ product_id: productId, quantity: 2, gross_unit_price: '113.00' }],
      idempotency_key: `e2e-486-b-${runtime.run_id}`,
      evidence: '手写收据',
    } }))
    const saleBId = saleB.data.sale_id
    const saleReturn = await data(await api.post(`/api/sales/${saleBId}/return`, { headers, data: {
      return_date: '2026-06-12', reason: '486验收退货',
      items: [{ product_id: productId, quantity: 1 }],
    } }))
    expect(entityId(saleReturn)).toBeTruthy()

    const list = await data(await api.get('/api/sales', { headers, params: { page_size: 100 } }))
    const orderNoA = list.items.find(item => item.id === saleAId).order_no
    const orderNoB = list.items.find(item => item.id === saleBId).order_no
    // 列表把单号拆成两行显示（前缀 + 序号），行定位用去掉尾段序号的前缀
    const rowKeyA = orderNoA.replace(/-[^-]+$/, '')
    const rowKeyB = orderNoB.replace(/-[^-]+$/, '')

    await page.goto('/sales-customers')
    await page.locator('.side-acct .el-select').click()
    await page.getByRole('option', { name: accountName, exact: true }).click()
    await expect(page.locator('.el-tabs__item.is-active')).toContainText('销售')
    const pane = page.locator('.el-tab-pane:visible')

    async function chooseCancel(row) {
      await row.getByRole('button', { name: '状态' }).hover()
      const item = page.locator('.el-dropdown-menu__item:visible', { hasText: '取消(退回库存)' }).last()
      await expect(item).toBeVisible()
      // 下拉菜单 hover 打开带过渡动画，等动画结束再点击菜单项
      await page.waitForFunction(() => {
        const nodes = [...document.querySelectorAll('.el-dropdown-menu__item')]
          .filter(el => el.offsetParent !== null && el.textContent.includes('取消(退回库存)'))
        const el = nodes[nodes.length - 1]
        if (!el) return false
        const root = el.closest('.el-popper') || el
        return root.getAnimations({ subtree: true }).every(a => a.playState !== 'running')
      })
      await item.click()
    }

    // 网页取消单据 A：失败提示指向收款原单与处理入口
    const rowA = pane.locator('.el-table__row').filter({ hasText: rowKeyA }).first()
    await expect(rowA).toBeVisible()
    const pendingA = page.waitForResponse(response =>
      response.url().includes(`/api/sales/${saleAId}`) && response.request().method() === 'PUT')
    await chooseCancel(rowA)
    const rejectedA = await pendingA
    expect(rejectedA.status()).toBe(409)
    const toastA = page.locator('.el-message').last()
    await expect(toastA).toContainText(`收款 #${receiptId}`)
    await expect(toastA).toContainText('reverse_receipt')
    await expect(toastA).toContainText(orderNoA)
    await expect(toastA).toContainText('不能直接取消')

    // 网页取消单据 B：失败提示指向退货记录与原单
    const rowB = pane.locator('.el-table__row').filter({ hasText: rowKeyB }).first()
    await expect(rowB).toBeVisible()
    const pendingB = page.waitForResponse(response =>
      response.url().includes(`/api/sales/${saleBId}`) && response.request().method() === 'PUT')
    await chooseCancel(rowB)
    const rejectedB = await pendingB
    expect(rejectedB.status()).toBe(409)
    const toastB = page.locator('.el-message').last()
    await expect(toastB).toContainText('已有部分退货')
    await expect(toastB).toContainText(orderNoB)
    await expect(toastB).toContainText('return_sale_order')

    // 报表页：四行分项与原单定位可见，放行条件已启用月结阻断
    await page.goto('/financial-reports')
    await page.locator('.side-acct .el-select').click()
    await page.getByRole('option', { name: accountName, exact: true }).click()
    await page.getByRole('tab', { name: '资产负债表', exact: true }).click()
    const checks = page.getByTestId('reconciliation-checks')
    await expect(checks).toBeVisible({ timeout: 15000 })
    await expect(page.getByTestId('check-row-balance_sheet_equation')).toBeVisible()
    await expect(page.getByTestId('check-row-business_reconciliation')).toBeVisible()
    await expect(page.getByTestId('check-row-bank_reconciliation')).toContainText('未对账')
    await expect(page.getByTestId('check-row-month_end')).toBeVisible()
    await expect(page.getByTestId('release-blocking-mode')).toHaveText('月结阻断已启用')
  } finally {
    await api.dispose()
  }
})
