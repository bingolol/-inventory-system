import { test, expect } from '@playwright/test'
import path from 'node:path'
import { loadIsolatedRuntime } from '../support/isolated-runtime'
import { createIsolatedApi } from '../support/isolated-api'
import { ensureBankReverseTargets, BANK_REVERSE_TARGET_DESCRIPTION } from '../support/fund-seed'
import { today } from '../../src/utils/date'

const runtime = loadIsolatedRuntime()
const proof = (page, name) => page.screenshot({
  path: path.join(runtime.output_dir, name + '.png'),
  animations: 'disabled',
  style: '.user-dropdown-trigger { visibility: hidden !important; }',
})
test.use({ viewport: { width: 1440, height: 900 } })

test('桌面两列可同时核对税额和价税合计，窄屏仍按原有顺序逐一填写', async ({ page }) => {
  await page.goto('/intake')
  await page.locator('.intake-container input[type=file]').setInputFiles({
    name: '虚构票面布局.pdf', mimeType: 'application/pdf', buffer: Buffer.from('%PDF-layout-only'),
  })
  await page.getByRole('row').filter({ hasText: '虚构票面布局.pdf' }).getByRole('button', { name: '补全', exact: true }).click()
  const face = page.getByRole('dialog', { name: '补全票面信息' })
  const total = face.getByText('价税合计', { exact: true })
  const tax = face.getByText('税额', { exact: true })
  const save = face.getByRole('button', { name: '保存', exact: true })
  await expect(total).toBeVisible()
  await expect(tax).toBeVisible()
  await expect(save).toBeVisible()
  const [a, b, c] = await Promise.all([total.boundingBox(), tax.boundingBox(), save.boundingBox()])
  expect(Math.abs(a.y - b.y)).toBeLessThan(4)
  expect(b.x).toBeGreaterThan(a.x + 280)
  expect(b.y).toBeLessThan(c.y - 20)
  await proof(page, 'desktop-two-column-invoice-facts')

  await page.setViewportSize({ width: 390, height: 844 })
  await expect(save).toBeVisible()
  const [smallTotal, smallTax] = await Promise.all([total.boundingBox(), tax.boundingBox()])
  expect(Math.abs(smallTotal.x - smallTax.x)).toBeLessThanOrEqual(34)
  expect(smallTax.y).toBeGreaterThan(smallTotal.y)
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(390)
  await face.getByRole('button', { name: '取消', exact: true }).click()
  await expect(face).toBeHidden()
})

test('暗色资产表单在同屏看到原值、使用寿命和开始折旧日', async ({ page }) => {
  await page.emulateMedia({ colorScheme: 'dark' })
  await page.goto('/fixed-assets')
  await page.getByRole('button', { name: '新增资产', exact: false }).click()
  const asset = page.getByRole('dialog', { name: '新增固定资产' })
  const original = asset.getByText('原值', { exact: true })
  const life = asset.getByRole('spinbutton', { name: '使用寿命（月）' })
  const start = asset.getByText('开始折旧日', { exact: true })
  const confirm = asset.getByRole('button', { name: '确认入账', exact: true })
  for (const field of [original, life, start, confirm]) await expect(field).toBeVisible()
  const [amountRect, startRect, confirmRect] = await Promise.all([original.boundingBox(), start.boundingBox(), confirm.boundingBox()])
  expect(amountRect.y).toBeLessThan(startRect.y)
  expect(startRect.y + startRect.height).toBeLessThan(confirmRect.y)
  await proof(page, 'desktop-asset-full-review-dark')
})

test('银行流水性质、归类及待分配分别核对原流水，取消不会发出新记账请求', async ({ page }) => {
  const { account } = await ensureBankReverseTargets()
  const outflowName = '虚构原偿还银行支出'
  const api = await createIsolatedApi(runtime, '银行三层弹窗')
  try {
    const outflow = await api.post('/api/bank-transactions', {
      data: { bank_account_id: account.id, transaction_type: 'outflow', amount: '42.00', transaction_date: today(), description: outflowName },
    })
    expect(outflow.ok()).toBeTruthy()
  } finally {
    await api.dispose()
  }
  const writes = []
  page.on('request', r => {
    const url = new URL(r.url())
    if (r.method() !== 'GET' && /^\/api\/bank-(?:transactions|accounts).*$/u.test(url.pathname)) writes.push(url.pathname)
  })
  await page.goto('/bank-accounts')
  const pick = page.locator('.app-body .el-select').first()
  await pick.click()
  await page.getByRole('option', { name: /E2E红冲测试银行/ }).click()
  const inflow = page.locator('.tbl tr').filter({ hasText: BANK_REVERSE_TARGET_DESCRIPTION })
  await inflow.getByRole('button', { name: '确认性质', exact: true }).click()
  const recognize = page.getByRole('dialog', { name: '确认流水性质并生成凭证' })
  await expect(recognize.getByText('关联已有流水，仅生成凭证')).toBeVisible()
  await recognize.getByRole('button', { name: '取消', exact: true }).click()
  await inflow.getByRole('button', { name: '认领现金流分类', exact: true }).click()
  const classify = page.getByRole('dialog', { name: '认领现金流量表分类' })
  await expect(classify.getByText(/不是新增或冲红现金流水/)).toBeVisible()
  await classify.getByRole('button', { name: '取消', exact: true }).click()
  const outflow = page.locator('.tbl tr').filter({ hasText: outflowName })
  await outflow.getByRole('button', { name: '生成偿还凭证', exact: true }).click()
  const repay = page.getByRole('dialog', { name: '生成待分配偿还凭证' })
  await expect(repay.getByText('不会新建银行支出')).toBeVisible()
  await expect(repay.getByText('42.00', { exact: true })).toBeVisible()
  await proof(page, 'desktop-bank-repay-review')
  await repay.getByRole('button', { name: '取消', exact: true }).click()
  expect(writes).toEqual([])
})

test('通过账龄选真实往来方与截止日，和对账汇总分开', async ({ page }) => {
  await page.goto('/finance/receivable/aging')
  await page.getByRole('tab', { name: '账龄分析', exact: true }).click()
  const age = page.getByRole('tabpanel', { name: '账龄分析', exact: true })
  await age.locator('.el-select').click()
  await page.getByRole('option', { name: /E2E分页客户/ }).first().click()
  const result = page.waitForResponse(r => /\/api\/finance\/receivable\/partner\//.test(r.url()) && r.ok())
  await age.getByTestId('filter-search').click()
  await result
  await expect(age.getByTestId('aging-applied-date')).toContainText('已查询截至')
  await expect(age.getByText('账龄区间', { exact: true })).toBeVisible()
  await expect(age.getByText('客户应收/应付余额', { exact: true })).toBeVisible()
})
