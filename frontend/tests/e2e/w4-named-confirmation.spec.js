import { test, expect } from '@playwright/test'
import { randomUUID } from 'node:crypto'
import { execFileSync } from 'node:child_process'
import { resolve } from 'node:path'
import { loadIsolatedRuntime, assertTestHealth } from '../support/isolated-runtime.js'

const runtime = loadIsolatedRuntime()
const driver = resolve(process.cwd(), 'tests/support/w4-approval-driver.py')
const date = '2026-12-16'


test('待确认卡显示当前账本和客户，取消不入账，批准后仅重试入账一次', async ({ page }) => {
  const fixture_id = randomUUID().replaceAll('-', '')
  function run(mode, fields = {}) {
    const stdout = execFileSync('python', ['-B', driver], {
      env: process.env, input: JSON.stringify({ mode, fixture_id, ...fields }),
      encoding: 'utf-8', timeout: 25000,
    })
    return JSON.parse(stdout.trim().split(/\r?\n/).at(-1))
  }
  for (const url of [runtime.backend_url, runtime.frontend_url]) {
    const health = await page.request.get(url + '/api/health')
    assertTestHealth(runtime, await health.json())
  }

  const fixture = run('seed')
  const [salesLedger, otherLedger] = fixture.accounts
  const empty = {
    sales: [], receipts: [], bank_transactions: [], vouchers: [],
    bank_balances: [[salesLedger, 0], [otherLedger, 0]],
  }
  expect(run('read')).toEqual(empty)

  await page.goto('/')
  async function select(name) {
    await page.locator('.side-acct .el-select').click()
    await page.getByRole('option', { name, exact: true }).click()
    await expect(page.locator('.side-acct')).toContainText(name)
  }
  const dialog = page.getByRole('dialog', { name: '操作确认' })
  const ask = amount => {
    const result = run('request', { amount, date })
    expect(result.is_error).toBe(false)
    expect(result.body.status).toBe('pending_confirmation')
    expect(result.body.confirm_token).toBeTruthy()
    return result.body.confirm_token
  }

  // The modal blocks account-switch controls when visible. First test the other
  // ledger while the pending request already exists, then switch to its ledger.
  await select(fixture.names[1])
  const canceledToken = ask(176)
  const wrongPoll = await page.waitForResponse(response =>
    new URL(response.url()).pathname === '/api/confirm/pending'
    && response.request().headers()['x-account-id'] === String(otherLedger) && response.ok())
  expect((await wrongPoll.json()).pending).toEqual([])
  await expect(dialog).toBeHidden()
  expect(run('read')).toEqual(empty)

  await select(fixture.names[0])
  async function checkCard(amount) {
    await expect(dialog).toBeVisible()
    const card = dialog.locator('.detail-row')
    await expect(card).toHaveCount(1)
    for (const text of [fixture.names[0], fixture.customer_name, fixture.bank_name, String(amount), date]) {
      await expect(card.locator('.detail-summary')).toContainText(text)
    }
    await expect(card.locator('.detail-summary')).not.toContainText(fixture.bank_number)
    return card
  }
  async function clickAndCheck(card, label, method, token) {
    const [response] = await Promise.all([
      page.waitForResponse(resp => new URL(resp.url()).pathname === '/api/confirm/' + token
        && resp.request().method() === method),
      card.getByRole('button', { name: label, exact: true }).click(),
    ])
    expect(response.ok()).toBe(true)
    await expect(dialog).toBeHidden()
    expect(run('read')).toEqual(empty)
  }

  const first = await checkCard(176)
  expect(run('read')).toEqual(empty)
  await clickAndCheck(first, '取消', 'DELETE', canceledToken)
  const token = ask(177)
  expect(token).not.toBe(canceledToken)
  const fresh = await checkCard(177)
  expect(run('read')).toEqual(empty)
  await clickAndCheck(fresh, '确认执行', 'POST', token)

  const applied = run('execute', { amount: 177, date, token })
  expect(applied.is_error).toBe(false)
  expect(applied.body.ok).not.toBe(false)
  const final = run('read')
  const saleId = final.sales[0]?.[0]
  const receiptId = final.receipts[0]?.[0]
  const bankEntryId = final.bank_transactions[0]?.[0]
  expect(saleId).toEqual(expect.any(Number))
  expect(receiptId).toEqual(expect.any(Number))
  expect(bankEntryId).toEqual(expect.any(Number))
  expect(final).toEqual({
    sales: [[saleId, salesLedger, fixture.customer_id, 177, date]],
    receipts: [[receiptId, salesLedger, fixture.bank_ids[0], 177, date, saleId, bankEntryId]],
    bank_transactions: [[bankEntryId, salesLedger, fixture.bank_ids[0], 177, date]],
    bank_balances: [[salesLedger, 177], [otherLedger, 0]],
    vouchers: [
      [fixture.codes[0], 'receipt', receiptId, 'posted', 2, 17700, 17700],
      [fixture.codes[0], 'sale_order', saleId, 'posted', 3, 17700, 17700],
    ],
  })
  // A lost result is recovered with the same facts/key, without a second approval.
  const replay = run('request', { amount: 177, date })
  expect(replay.is_error).toBe(false)
  expect(replay.body.ok).toBe(true)
  expect(replay.body.result).toEqual({
    ...applied.body.result, sale_id: saleId, receipt_id: receiptId,
    bank_transaction_id: bankEntryId, idempotent_replay: true,
  })
  expect(run('read')).toEqual(final)
})
