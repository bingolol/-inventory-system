import { test, expect } from '@playwright/test'
import path from 'node:path'
import { loadIsolatedRuntime } from '../support/isolated-runtime'
import { createIsolatedApi } from '../support/isolated-api'
import { formatMoney } from '../../src/utils/format'

const runtime = loadIsolatedRuntime()
const REPORT_DATE = '2026-10-31'
const ACCOUNT = '合成桌面报表工作室'
const reportParams = { report_type: 'monthly', date: REPORT_DATE, reconcile: true }
const endParams = { statement: 'balance_sheet', line: 'BS-1', column: 'end_amount' }
test.use({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 2 })

async function read(response) {
  expect(response.ok(), await response.text()).toBeTruthy()
  return response.json()
}

const signature = rows => rows.map(({ line_no, name, end_amount, start_amount, end_status, start_status }) =>
  ({ line_no, name, end_amount, start_amount, end_status, start_status }))

test('小企资产负债表保留53行和两列原值，零差额不警示，18条真正来源可收放与打开原凭证', async ({ page }) => {
  test.setTimeout(60000)
  const api = await createIsolatedApi(runtime, '小企资产负债表密度')
  const writes = []
  page.on('request', req => {
    const name = new URL(req.url()).pathname
    if (req.method() !== 'GET' && /^\/api\/(bank|financial-reports|finance\/journal|report-explanations)/.test(name)) {
      writes.push([name, req.method()])
    }
  })
  try {
    const company = await read(await api.post('/api/accounts', { data: {
      name: ACCOUNT, code: 'E2E-BS-DRAWER', type: 'company', taxpayer_type: 'small_scale', urban_tax_rate_tier: 'city',
    } }))
    const headers = { 'X-Account-ID': String(company.id) }
    const open = await api.post('/api/opening-balances', { headers, data: {
      date: '2026-01-01', cash_balance: '0', bank_balance: '1000.00', accounts_receivable: '0', inventory_value: '80.00',
      fixed_assets_original: '1200.00', accumulated_depreciation: '0', intangible_assets_original: '0',
      accumulated_amortization: '0', accounts_payable: '120.00', tax_payable: '0', long_term_borrowings: '0',
      paid_in_capital: '2160.00', retained_earnings: '0', force: false,
    } })
    expect(open.status(), await open.text()).toBe(200)
    const bank = await read(await api.post('/api/bank-accounts', { headers, data: {
      bank_name: '合成经营账户', account_number: 'E2E-BS-ONLY', balance: '0.00',
    } }))
    for (let i = 1; i <= 17; i += 1) {
      const seed = await api.post('/api/bank/entry', { headers, data: {
        entry_type: 'interest_income', amount: (i / 10).toFixed(2), bank_account_id: bank.id,
        transaction_date: `2026-09-${String(i + 1).padStart(2, '0')}`, description: `合成利息来源 ${i}`,
      } })
      expect(seed.ok(), await seed.text()).toBeTruthy()
    }
    const before = await read(await api.get('/api/financial-reports/cwbb-xqykjzz', { headers, params: reportParams }))
    const bankBefore = before.balance_sheet.find(row => row.line_no === 1)
    expect(Number(bankBefore.end_amount)).toBe(1015.30)
    expect(Number(bankBefore.start_amount)).toBe(1000)
    expect(Number(before.balance_sheet.find(row => row.line_no === 30).end_amount)).toBe(2295.30)
    expect(Number(before.balance_sheet.find(row => row.line_no === 53).end_amount)).toBe(2295.30)
    const anchor = `${before.report_type}:${before.period_start}:${before.period_end}`
    const liveTrace = await read(await api.get('/api/report-trace', { headers,
      params: { ...endParams, anchor_key: anchor },
    }))
    expect(Number(liveTrace.difference.amount)).toBe(0)
    const origin = liveTrace.components.find(component => component.sources?.length >= 18)
    expect(origin.sources).toHaveLength(18)

    await page.goto('/financial-reports?tab=cwbb-xqykjzz')
    await page.locator('.side-acct .el-select').click()
    await page.getByRole('option', { name: ACCOUNT, exact: true }).click()
    const report = page.getByTestId('cwbb-report')
    await report.getByLabel('报表日期', { exact: true }).fill(REPORT_DATE)
    await report.getByLabel('报表日期', { exact: true }).press('Tab')
    const sheet = page.getByTestId('small-balance-sheet')
    await expect(sheet.getByTestId('balance-report-period')).toHaveText(`${before.period_start} 至 ${before.period_end}`)
    await expect(sheet.getByRole('table').locator('tr[data-line]')).toHaveCount(before.balance_sheet.length)
    expect(before.balance_sheet).toHaveLength(53)
    const rowFor = number => sheet.locator(`tr[data-line="${number}"]`)
    for (const row of before.balance_sheet) {
      const locator = rowFor(row.line_no)
      await expect(locator.getByRole('rowheader')).toHaveText(row.name)
      for (const [index, col] of ['end', 'start'].entries()) {
        const expected = row[`${col}_status`] === 'not_applicable' ? '—'
          : row[`${col}_amount`] == null ? '待确认' : formatMoney(row[`${col}_amount`])
        await expect(locator.getByRole('button').nth(index).locator('span').first()).toHaveText(expected)
      }
    }
    await expect(sheet.getByText('所有者权益', { exact: true })).toHaveCount(1)
    await expect(rowFor(10)).toHaveClass(/balance-subitem/)
    await expect(rowFor(15)).toHaveClass(/balance-subtotal/)
    await expect(rowFor(53)).toHaveClass(/balance-total/)
    await expect(sheet.locator('.balance-value--zero').first()).toContainText('0.00')
    await expect(sheet.locator('.balance-value--na').first()).toContainText('—')
    await expect(sheet.locator('.balance-value--pending').first()).toContainText('待确认')
    await sheet.evaluate(el => el.scrollIntoView({block: 'start'}))
    const heading = await sheet.boundingBox()
    await page.screenshot({ path: path.join(runtime.output_dir, 'balance-sheet-desktop-light.png'), clip: {
      x: Math.round(heading.x), y: Math.max(0, Math.round(heading.y)), width: Math.floor(heading.width), height: 671,
    }, animations: 'disabled' })

    const end = rowFor(1).getByRole('button', { name: /期末/ })
    await end.press('Enter')
    const trace = page.getByTestId('report-trace-drawer')
    const dialog = page.locator('.report-trace-drawer:visible')
    await expect(trace.getByTestId('trace-at-a-glance')).toContainText('1,015.30')
    await expect(trace.getByTestId('trace-unexplained')).toContainText('组成项已对上')
    await expect(trace.getByTestId('trace-amount-difference')).toHaveCount(0)
    await expect(trace.getByTestId('trace-rule-review')).toHaveText('规则有待核对')
    await expect(trace.getByTestId('trace-report-period')).toContainText(before.period_start)
    await expect(trace.getByTestId('trace-draft-action')).toContainText('不改账，也不会报送税务')
    const drawerBounds = await dialog.boundingBox()
    const contentBounds = await trace.boundingBox()
    await page.screenshot({ path: path.join(runtime.output_dir, 'balance-trace-review-light.png'), clip: {
      x: Math.round(drawerBounds.x), y: Math.round(drawerBounds.y), width: Math.floor(drawerBounds.width),
      height: Math.ceil(contentBounds.y + contentBounds.height - drawerBounds.y + 12),
    }, animations: 'disabled' })
    await trace.getByRole('button', { name: /^金额构成与解释/ }).click()
    // 组件展开后，科目/来源期间、规则缺口和税务口径独立，不因金额对上而掩盖。
    const component = trace.getByRole('row').filter({ hasText: origin.label })
    await component.getByRole('button', { name: '展开当前行' }).click()
    const detail = trace.getByTestId('trace-component-detail')
    await expect(detail.getByTestId('component-source-period')).toContainText(origin.period)
    await expect(detail.getByTestId('component-rule-gap')).toContainText(origin.gap_reason || '知识库没有该科目的生效规则')
    await expect(detail.getByTestId('component-tax')).toContainText('税务口径')
    const sources = detail.getByTestId('component-trace-sources')
    const rows = sources.locator('tbody tr')
    await expect(rows).toHaveCount(5)
    await expect(sources.getByRole('button', { name: '展开全部 18 条来源' })).toBeVisible()
    await page.setViewportSize({ width: 1024, height: 810 })
    await page.emulateMedia({ colorScheme: 'dark', reducedMotion: 'reduce' })
    await detail.screenshot({ path: path.join(runtime.output_dir, 'balance-trace-sources-dark.png'), animations: 'disabled' })
    await sources.getByRole('button', { name: '展开全部 18 条来源' }).click()
    await expect(rows).toHaveCount(18)
    for (const [i, source] of origin.sources.entries()) {
      const readableName = source.display_ref || source.note
      expect(readableName).toBeTruthy()
      await expect(rows.nth(i)).toContainText(readableName)
      await expect(rows.nth(i)).toContainText(source.period)
      await expect(rows.nth(i)).toContainText(formatMoney(source.amount))
    }
    const sourceVoucher = await read(await api.get(`/api/finance/journal/moves/${origin.sources[0].source_id}`, { headers }))
    const link = sources.getByRole('link', { name: `查看凭证 ${sourceVoucher.name}（新窗口）`, exact: true })
    const popupPromise = page.context().waitForEvent('page')
    await link.click()
    const voucher = await popupPromise
    await expect(voucher.getByTestId('journal-detail-review')).toContainText(sourceVoucher.name)
    expect(['bank_fee_entry', 'opening_balance']).toContain(sourceVoucher.move_type)
    const typeName = sourceVoucher.move_type === 'bank_fee_entry' ? '银行手续费／利息' : '期初余额'
    await expect(voucher.getByTestId('journal-detail-review').getByText(typeName, { exact: true })).toBeVisible()
    await expect(voucher.getByTestId('journal-detail-review')).toContainText(ACCOUNT)
    await voucher.close()
    await sources.getByRole('button', { name: '收起至前 5 条' }).click()
    await expect(rows).toHaveCount(5)
    await dialog.locator('.el-drawer__close-btn').click()
    await expect(trace).toBeHidden()
    await sheet.locator('tbody').last().evaluate(el => el.scrollIntoView({block: 'end'}))
    const totals = await rowFor(53).boundingBox()
    const tableBounds = await sheet.boundingBox()
    await page.screenshot({ path: path.join(runtime.output_dir, 'balance-sheet-totals-dark.png'), clip: {
      x: Math.round(tableBounds.x), y: Math.max(0, Math.round(totals.y + totals.height - 505)),
      width: Math.floor(tableBounds.width), height: 505,
    }, animations: 'disabled' })

    await rowFor(1).getByRole('button', { name: /年初/ }).click()
    await expect(trace.getByTestId('trace-at-a-glance')).toContainText('1,000.00')
    await expect(dialog.getByRole('heading', { name: '货币资金 · 年初' })).toBeVisible()
    await page.setViewportSize({ width: 390, height: 844 })
    const geometry = await dialog.locator('.el-drawer__body').evaluate(el => ({
      drawerOverflow: el.scrollWidth - el.clientWidth, pageWidth: document.documentElement.scrollWidth,
    }))
    expect(geometry).toEqual({ drawerOverflow: 0, pageWidth: 390 })
    await dialog.locator('.el-drawer__close-btn').click()
    await expect(trace).toBeHidden()
    // 现有手机外壳的菜单可折叠；在读表宽度下两列都需完整，不隐藏行或余额。
    await page.getByRole('button', { name: '折叠菜单', exact: true }).click()
    await expect(page.getByRole('button', { name: '展开菜单', exact: true })).toBeVisible()
    await expect.poll(() => sheet.locator('.balance-table-shell').evaluate(el => el.scrollWidth - el.clientWidth)).toBe(0)
    expect(writes).toEqual([])
    const after = await read(await api.get('/api/financial-reports/cwbb-xqykjzz', { headers, params: reportParams }))
    expect(signature(after.balance_sheet)).toEqual(signature(before.balance_sheet))

    // 保留真实非零的版本差。仅在端到端展示测试中，将已保存版本的真实接口响应
    // 送入同一财务报表下钻组件；实时主表仍正常读原接口，不新增历史版本入口。
    const saved = await read(await api.post('/api/report-versions', { headers, data: {
      report_type: 'monthly', date: REPORT_DATE, basis_note: '合成实验：保存利息发生前快照',
      expected_fingerprint: after.prepared_fingerprint,
    } }))
    const newer = await api.post('/api/bank/entry', { headers, data: {
      entry_type: 'interest_income', amount: '5.50', bank_account_id: bank.id,
      transaction_date: '2026-10-18', description: '合成后录入的版本差来源',
    } })
    expect(newer.ok(), await newer.text()).toBeTruthy()
    const snapshotTrace = await read(await api.get(`/api/report-versions/${saved.id}/trace`, { headers, params: endParams }))
    expect(Number(snapshotTrace.difference.amount)).toBe(-5.50)
    expect(snapshotTrace.difference.reason).toMatch(/保留为未解释来源/)
    await page.route('**/api/report-trace?**', async route => {
      const query = new URL(route.request().url()).searchParams
      if (query.get('line') === endParams.line && query.get('column') === endParams.column) {
        await route.fulfill({ json: snapshotTrace })
      } else await route.continue()
    })
    await end.click()
    await expect(trace.getByTestId('trace-unexplained')).toContainText('有未解释差额')
    const warning = trace.getByTestId('trace-amount-difference')
    await expect(warning).toContainText('-5.50 元')
    await expect(warning).toContainText(snapshotTrace.difference.reason)
  } finally {
    await api.dispose()
  }
})
