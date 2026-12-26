import { test, expect } from '@playwright/test'
import { createIsolatedApi } from '../support/isolated-api'
import { loadIsolatedRuntime } from '../support/isolated-runtime'

const runtime = loadIsolatedRuntime()
test.use({ viewport: { width: 1024, height: 768 }, colorScheme: 'dark' })

test('期初历史只读，更正先预览影响再确认，新期初只生效一次', async ({ page }) => {
  const api = await createIsolatedApi(runtime, '期初历史只读与安全更正，只用新合成账本')
  try {
    const book = await api.post('/api/accounts', { data: { name: '合成期初确认账本', code: 'E2E-OPENING-REVIEW',
      type: 'company', taxpayer_type: 'small_scale', urban_tax_rate_tier: 'city' } })
    expect(book.status(), await book.text()).toBe(200)
    const headers = { 'X-Account-ID': String((await book.json()).id) }
    const seeded = await api.post('/api/opening-balances', { headers, data: {
      date: '2026-01-01', cash_balance: 0, bank_balance: '100.00', accounts_receivable: 0, inventory_value: 0,
      fixed_assets_original: 0, accumulated_depreciation: 0, intangible_assets_original: 0, accumulated_amortization: 0,
      accounts_payable: 0, tax_payable: 0, long_term_borrowings: 0, paid_in_capital: '100.00', retained_earnings: 0, force: false,
    } })
    expect(seeded.status(), await seeded.text()).toBe(200)
    const old = await api.get('/api/opening-balances', { headers })
    expect(old.ok()).toBeTruthy()
    const snapshot = await old.json()
    const writes = []
    page.on('request', req => {
      if (req.method() !== 'GET' && new URL(req.url()).pathname.startsWith('/api/opening-balances')) {
        writes.push({ verb: req.method(), force: req.postDataJSON()?.force ?? null })
      }
    })
    await page.goto('/financial-reports?tab=opening-balance')
    await page.locator('.side-acct .el-select').click()
    await page.getByRole('option', { name: '合成期初确认账本', exact: true }).click()
    const opening = page.getByRole('tabpanel', { name: '期初余额', exact: true })
    const history = opening.getByRole('row').filter({ hasText: '2026-01-01' })
    await expect(history).toContainText('¥100.00')
    await expect(history.getByRole('button', { name: '编辑', exact: true })).toHaveCount(0)
    await expect(history.getByRole('button', { name: '删除', exact: true })).toHaveCount(0)

    await history.getByRole('button', { name: '查看', exact: true }).click()
    const detail = page.getByRole('dialog', { name: '期初记录详情（只读）', exact: true })
    await expect(detail).toBeVisible()
    await expect(detail).toContainText('2026-01-01')
    await expect(detail).toContainText('100.00')
    const voucher = detail.getByTestId('opening-original-voucher')
    await expect(voucher).toBeVisible()
    await expect(voucher).toContainText('查看原凭证 #')
    await expect(voucher).toHaveAttribute('href', /\/finance\/books\?tab=journal&move_id=\d+/)
    await page.keyboard.press('Escape')
    await expect(detail).toBeHidden()

    await history.getByRole('button', { name: '更正', exact: true }).click()
    const correction = page.getByRole('dialog', { name: '期初更正', exact: true })
    await expect(correction).toBeVisible()
    await expect(correction.getByTestId('opening-correction-readonly')).toContainText('不能直接编辑、删除或重建')
    await expect(correction).toContainText('保留原记录和原凭证')
    await expect(correction.getByTestId('opening-original-voucher')).toBeVisible()
    await expect(correction.getByTestId('opening-correction-guidance')).toContainText('办理更正时请引用记录编号')
    await expect(correction.getByRole('button', { name: '确认重建', exact: true })).toHaveCount(0)
    await expect(correction.getByTestId('opening-correction-confirm-btn')).toBeDisabled()
    await page.keyboard.press('Escape')
    await expect(correction).toBeHidden()
    expect(writes).toEqual([])

    // 主表单不直接重建：提示走更正入口
    const mainForm = opening.locator('.ob-main-form')
    await mainForm.getByPlaceholder('选择日期', { exact: true }).fill('2026-01-02')
    await mainForm.getByPlaceholder('选择日期', { exact: true }).press('Tab')
    for (const label of ['银行存款', '实收资本']) {
      const field = mainForm.locator('.ob-field').filter({ has: page.getByText(label, { exact: true }) }).getByRole('spinbutton')
      await field.fill('200')
      await field.press('Tab')
    }
    await expect(mainForm.locator('.ob-bar')).toContainText('资产负债平衡')
    await opening.getByRole('button', { name: '保存期初', exact: true }).click()
    const alertBox = page.getByRole('dialog', { name: '期初不能直接重建', exact: true })
    await expect(alertBox).toBeVisible()
    await expect(alertBox).toContainText('本页不直接重建期初')
    await expect(alertBox).toContainText('更正')
    await alertBox.getByRole('button', { name: '知道了', exact: true }).click()
    await expect(alertBox).toBeHidden()
    expect(writes).toEqual([{ verb: 'POST', force: false }])
    const saved = await api.get('/api/opening-balances', { headers })
    expect(saved.ok()).toBeTruthy()
    expect(await saved.json()).toEqual(snapshot)

    // 走更正入口：预览前后影响，确认后新期初只生效一次
    await history.getByRole('button', { name: '更正', exact: true }).click()
    await expect(correction).toBeVisible()
    const correctionDate = correction.getByPlaceholder('选择日期', { exact: true })
    await correctionDate.fill('2026-07-01')
    await correctionDate.press('Tab')
    for (const label of ['银行存款', '实收资本']) {
      const field = correction.locator('.ob-field').filter({ has: page.getByText(label, { exact: true }) }).getByRole('spinbutton')
      await field.fill('200')
      await field.press('Tab')
    }
    await correction.getByTestId('opening-correction-preview-btn').click()
    const preview = correction.getByTestId('opening-correction-preview')
    await expect(preview).toBeVisible()
    await expect(preview.getByTestId('opening-correction-applyable')).toContainText('可以更正')
    const table = preview.getByTestId('opening-preview-table')
    await expect(table).toContainText('2026-01-01')
    await expect(table).toContainText('2026-07-01')
    await expect(table).toContainText('100.00')
    await expect(table).toContainText('200.00')
    await expect(table).toContainText('+¥100.00')
    await expect(preview.getByTestId('opening-preview-periods')).toContainText('2026-01 至 2026-07')
    await expect(correction.getByTestId('opening-correction-confirm-btn')).toBeEnabled()
    expect(writes).toEqual([
      { verb: 'POST', force: false },
      { verb: 'POST', force: null },
    ])

    await correction.getByTestId('opening-correction-confirm-btn').click()
    const confirmBox = page.getByRole('dialog', { name: '确认更正期初', exact: true })
    await expect(confirmBox).toBeVisible()
    await expect(confirmBox).toContainText('保留为历史')
    await expect(confirmBox).toContainText('只生效一次')
    await confirmBox.getByRole('button', { name: '确认更正', exact: true }).click()
    await expect(correction).toBeHidden()
    await expect(opening.getByRole('row').filter({ hasText: '2026-07-01' })).toContainText('¥200.00')
    await expect(opening.getByRole('row').filter({ hasText: '2026-01-01' })).toHaveCount(0)
    expect(writes).toEqual([
      { verb: 'POST', force: false },
      { verb: 'POST', force: null },
      { verb: 'POST', force: true },
    ])
    const active = await api.get('/api/opening-balances', { headers })
    const activeRows = await active.json()
    expect(activeRows).toHaveLength(1)
    expect(activeRows[0].date).toBe('2026-07-01')
    expect(Number(activeRows[0].bank_balance)).toBe(200)
    const report = await api.get('/api/financial-reports/balance-sheet?date=2026-07-01', { headers })
    expect(report.status(), await report.text()).toBe(200)
    const sheet = await report.json()
    expect(Number(sheet.monetary_funds)).toBe(200)
    expect(Number(sheet.total_assets)).toBe(200)
    expect(Number(sheet.total_equity)).toBe(200)
  } finally {
    await api.dispose()
  }
})
