import { test, expect } from '@playwright/test'
import { loadIsolatedRuntime } from '../support/isolated-runtime.js'

const runtime = loadIsolatedRuntime()

function formField(dialog, label) {
  return dialog.locator('.ff').filter({ hasText: label }).first()
}

async function chooseOption(page, name) {
  await page.getByRole('option', { name, exact: true }).click()
}

test('网页缴款选择税种属期后自动带出申报快照、应缴未缴额和三行借方', async ({ page }) => {
  await page.goto('/funds/transactions?tab=payment')
  const token = await page.evaluate(() => localStorage.getItem('auth_access_token'))
  const baseHeaders = {
    'X-Instance-ID': runtime.identity.instance_id,
    'X-Operator': 'user',
    Authorization: `Bearer ${token}`,
  }

  const created = await page.request.post(`${runtime.backend_url}/api/accounts`, {
    headers: baseHeaders,
    data: { name: '缴税表单测试公司', code: 'TAX-PAY-BROWSER', type: 'company', taxpayer_type: 'small_scale', urban_tax_rate_tier: 'city' },
  })
  expect(created.status()).toBe(200)
  const accountId = (await created.json()).id
  const accountHeaders = { ...baseHeaders, 'X-Account-ID': String(accountId) }

  const opening = await page.request.post(`${runtime.backend_url}/api/opening-balances`, {
    headers: accountHeaders,
    data: {
      date: '2026-01-01',
      cash_balance: '100.00', bank_balance: 0, accounts_receivable: 0, inventory_value: 0,
      fixed_assets_original: 0, accumulated_depreciation: 0,
      intangible_assets_original: 0, accumulated_amortization: 0,
      accounts_payable: 0, tax_payable: 0, long_term_borrowings: 0,
      paid_in_capital: '100.00', retained_earnings: 0, force: false,
    },
  })
  expect(opening.status()).toBe(200)

  const vat = await page.request.post(`${runtime.backend_url}/api/tax/declare`, {
    headers: accountHeaders,
    data: { period: '2026-Q3', taxpayer_type: 'small_scale' },
  })
  expect(vat.status()).toBe(200)

  const surcharge = await page.request.post(`${runtime.backend_url}/api/tax/surcharge-declaration`, {
    headers: accountHeaders,
    data: {
      period: '2026-Q3',
      urban_construction_tax_l1: 7,
      education_surcharge_l1: 3,
      local_education_surcharge_l1: 2,
    },
  })
  expect(surcharge.status()).toBe(200)

  await page.reload()
  await page.locator('.side-acct .el-select').click()
  await chooseOption(page, '缴税表单测试公司')

  await page.getByRole('button', { name: /新增付款/ }).click()
  const dialog = page.getByRole('dialog', { name: '新增付款', exact: true })
  await expect(dialog).toBeVisible()

  await formField(dialog, '付款类型').locator('.el-select').click()
  await chooseOption(page, '缴税')
  await formField(dialog, '缴款税种').locator('.el-select').click()
  await chooseOption(page, '附加税')

  const statusResponse = page.waitForResponse(response =>
    response.url().includes('/api/tax/declaration-status')
    && response.url().includes('tax_type=surcharge'))
  await formField(dialog, '缴款属期').locator('input').fill('2026-09')
  await formField(dialog, '缴款属期').locator('input').press('Tab')
  expect((await statusResponse).status()).toBe(200)

  await expect(dialog).toContainText('已申报未缴')
  await expect(dialog).toContainText('2026-Q3')
  await expect(dialog).toContainText('12.00')
  await expect(dialog).toContainText('222110 应交城市维护建设税')
  await expect(dialog).toContainText('222111 应交教育费附加')
  await expect(dialog).toContainText('222112 应交地方教育附加')
  await expect(formField(dialog, '付款金额').locator('input')).toHaveValue('12')

  const createdPayment = page.waitForResponse(response =>
    response.url().endsWith('/api/payments') && response.request().method() === 'POST')
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  expect((await createdPayment).status()).toBe(200)
  await expect(dialog).toBeHidden()
  await expect(page.locator('.el-table__row').filter({ hasText: '附加税 2026-Q3' }).first()).toBeVisible()

  const payments = await page.request.get(`${runtime.backend_url}/api/payments?page=1&page_size=50`, {
    headers: accountHeaders,
  })
  expect(payments.status()).toBe(200)
  const paymentRows = (await payments.json()).items
  const saved = paymentRows.find(row => row.tax_type === 'surcharge' && row.tax_period === '2026-Q3')
  expect(saved).toBeTruthy()
  expect(Number(saved.amount)).toBe(12)

  await page.getByRole('button', { name: /新增付款/ }).click()
  const secondDialog = page.getByRole('dialog', { name: '新增付款', exact: true }).last()
  await formField(secondDialog, '付款类型').locator('.el-select').click()
  await chooseOption(page, '缴税')
  await formField(secondDialog, '缴款税种').locator('.el-select').click()
  await chooseOption(page, '附加税')
  await formField(secondDialog, '缴款属期').locator('input').fill('2026-06')
  await formField(secondDialog, '缴款属期').locator('input').press('Tab')

  await expect(secondDialog).toContainText('该属期还没有申报快照')
  await expect(formField(secondDialog, '付款金额').locator('input')).toHaveValue('0')
})
