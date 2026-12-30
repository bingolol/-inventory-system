
import { test, expect } from '@playwright/test'
import { randomUUID } from 'node:crypto'
import { join } from 'node:path'
import { loadIsolatedRuntime } from '../support/isolated-runtime.js'
import { createIsolatedApi } from '../support/isolated-api.js'

const runtime = loadIsolatedRuntime()
async function payload(response) {
  expect(response.ok(), await response.text()).toBe(true)
  return response.json()
}
const id = entity => entity.id ?? entity.entity_id

for (const sale of [true, false]) {
  const type = sale ? '销售' : '采购'
  const rule = sale ? 'sale' : 'purchase'
  const apiRoot = sale ? '/api/sales' : '/api/purchases'
  const route = sale ? '/sales-customers' : '/supply-chain'
  test(`无票${type}丢失回执，刷新或换账不重录，核对后可明确另记同额新单`, async ({ page }) => {
    const api = await createIsolatedApi(runtime, '无票单恢复：独立合成账本')
    const tag = randomUUID().slice(0, 8)
    const name = '无票恢复测试' + tag
    const businessDate = '2026-06-05'
    const records = [], prepared = []
    try {
      // Each case owns fresh synthetic books; tests never acknowledge another case's unresolved original.
      const companyA = await payload(await api.post('/api/accounts', {data: {
        code: 'QA-NOINV-A-' + tag, name: '无票独立主测试账' + tag,
        type: 'company', taxpayer_type: 'small_scale', urban_tax_rate_tier: 'city',
        initial_effective_date: '2026-01-01',
      }}))
      const primaryHeaders = {'X-Account-ID': String(companyA.id), 'X-Ledger-UID': companyA.ledger_uid}
      const companyB = await payload(await api.post('/api/accounts', { data: {
        code: 'QA-NOINV-' + tag, name: '独立另一账本' + tag,
        type: 'company', taxpayer_type: 'small_scale', urban_tax_rate_tier: 'city',
      } }))
      const entity = await payload(await api.post(sale ? '/api/customers' : '/api/suppliers', {
        headers: primaryHeaders, data: { name, confirm_duplicate_name: false },
      }))
      const sku = 'QA-NOINV-' + tag
      await payload(await api.post('/api/products', { headers: primaryHeaders, data: {
        name: '独立测试商品' + tag, sku, category: sale ? '服务' : '商品', unit: '件',
        track_inventory: !sale, purchase_price: 45, sale_price: 174, initial_stock: 0, min_stock: 0,
      } }))
      const isPost = url => url.pathname.startsWith(apiRoot + '/no-invoice/attempt/') && url.pathname.endsWith('/execute')
      const isReserve = url => url.pathname === apiRoot + '/no-invoice/attempt'
      page.on('request', request => {
        if (request.method() === 'POST' && isReserve(new URL(request.url()))) prepared.push(request.postDataJSON())
      })
      let signalReceived, allowCommit, markCommitted, releaseResponse
      const waitingToCommit = new Promise(resolve => { signalReceived = resolve })
      const readyToCommit = new Promise(resolve => { allowCommit = resolve })
      const originalWrite = new Promise(resolve => { markCommitted = resolve })
      const held = new Promise(resolve => { releaseResponse = resolve })
      await page.route(isPost, async intercepted => {
        if (intercepted.request().method() !== 'POST') return intercepted.continue()
        records.push({ path: new URL(intercepted.request().url()).pathname, headers: intercepted.request().headers() })
        if (records.length !== 1) return intercepted.continue()
        try {
          signalReceived()
          await readyToCommit
          // The real server commits before the browser's result is aborted.
          markCommitted(await payload(await intercepted.fetch()))
          await held
        } finally {
          await intercepted.abort('failed')
        }
      })
      const panel = () => page.getByRole('tabpanel', { name: type, exact: true })
      const dialog = () => page.getByRole('dialog', { name: '新建无票' + type, exact: true })
      const recovery = () => dialog().getByTestId('no-invoice-recovery')
      async function open() {
        await panel().getByRole('button', { name: '新建无票' + type, exact: true }).click()
        await expect(dialog()).toBeVisible()
      }
      async function close() {
        await dialog().getByRole('button', { name: '关闭', exact: true }).click()
        await expect(dialog()).toBeHidden()
      }
      async function changeLedger(account) {
        await page.locator('.side-acct .el-select').click()
        await page.getByRole('option', { name: account.name, exact: true }).click()
        await expect(page.locator('.side-acct')).toContainText(account.name)
      }
      async function fill() {
        const d = dialog()
        await d.locator('.items-block .el-select').click()
        await page.getByRole('option').filter({ hasText: sku }).click()
        await d.locator('.el-form-item').filter({ hasText: sale ? '客户（可空=散客）' : '供应商' }).locator('.el-select').click()
        await page.getByRole('option', { name, exact: true }).click()
        const date = d.locator('.el-form-item').filter({ hasText: sale ? '销售日期' : '采购日期' }).locator('input')
        await date.fill(businessDate)
        await date.press('Tab')
        await d.getByRole('textbox', { name: '备注', exact: true }).fill('同一笔合成业务 ' + tag)
        const price = d.locator('.items-block .el-input-number input').nth(1)
        await price.fill('174')
        await price.press('Tab')
        await expect(d.locator('.items-total')).toContainText('¥174.00')
      }
      async function read(ledger) {
        const data = await payload(await api.get(apiRoot, {
          headers: { 'X-Account-ID': String(ledger.id), 'X-Ledger-UID': ledger.ledger_uid },
          params: sale ? { customer_id: id(entity), include_receivable: true, page_size: 100 }
            : { keyword: name, page_size: 100 },
        }))
        return data.items.filter(item => item[sale ? 'customer_id' : 'supplier_id'] === id(entity))
      }
      const wire = () => page.waitForResponse(r => isPost(new URL(r.url())) && r.request().method() === 'POST')

      await page.goto(route)
      await changeLedger(companyA)
      await open()
      await fill()
      const send = dialog().getByRole('button', { name: '提交', exact: true })
      await send.evaluate(button => { button.click(); button.click() })
      await waitingToCommit
      try {
        expect(records).toHaveLength(1)
        expect(await read(companyA)).toEqual([])
        const staged = await payload(await api.get(apiRoot + '/no-invoice/attempt', { headers: primaryHeaders }))
        expect(staged.attempt.state).toBe('reserved')
      } finally { allowCommit() }
      const acknowledged = await originalWrite
      const firstId = acknowledged.attempt.receipt.order_id
      try {
        expect((await read(companyA)).map(x => x.id)).toEqual([firstId])
      } finally { releaseResponse() }
      // The catch handler now reads the durable receipt, it cannot issue a second write.
      await expect(dialog().getByText(/沿用原单/)).toBeVisible()
      await page.screenshot({ path: join(runtime.output_dir, rule + '-before-reload.png'), animations: 'disabled' })

      await page.reload()
      await open()
      await expect(dialog().getByText(/沿用原单/)).toBeVisible()
      await expect(dialog().getByRole('button', { name: '提交', exact: true })).toHaveCount(0)
      await close()
      await changeLedger(companyB)
      await open()
      await expect(recovery()).toHaveCount(0)
      await expect(dialog().getByText(name, { exact: true })).toHaveCount(0)
      expect(await read(companyB)).toEqual([])
      expect(records).toHaveLength(1)
      await close()
      await changeLedger(companyA)
      await open()
      await expect(dialog().getByText(/沿用原单/)).toBeVisible()
      expect(records).toHaveLength(1)
      expect((await read(companyA)).map(x => x.id)).toEqual([firstId])
      await page.screenshot({ path: join(runtime.output_dir, rule + '-after-recovery.png'), animations: 'disabled' })

      // This is now a freshly and explicitly authorized new entry.
      await dialog().getByRole('button', { name: '已核对原单，另记一笔', exact: true }).click()
      await expect(dialog().getByRole('button', { name: '提交', exact: true })).toBeVisible()
      await fill()
      const newRequest = wire()
      await dialog().getByRole('button', { name: '提交', exact: true }).click()
      const newOrder = await payload(await newRequest)
      const secondId = newOrder.attempt.receipt.order_id
      expect(secondId).not.toBe(firstId)
      expect(newOrder.replay).toBe(false)
      expect(records[1].path).not.toBe(records[0].path)
      expect(records[1].headers['x-instance-id']).toBe(runtime.identity.instance_id)
      expect(records[1].headers['x-account-id']).toBe(String(companyA.id))
      expect(records[1].headers['x-ledger-uid']).toBe(companyA.ledger_uid)
      const [oldBody, freshBody] = prepared
      expect({ ...freshBody, idempotency_key: undefined }).toEqual({ ...oldBody, idempotency_key: undefined })
      expect((await read(companyA)).map(x => x.id).sort((a,b) => a-b)).toEqual([firstId, secondId])
      expect(await read(companyB)).toEqual([])
      const journals = await payload(await api.get('/api/finance/journal/moves', { headers: primaryHeaders, params: {
        date_from: businessDate, date_to: businessDate, move_type: rule + '_order', state: 'posted', page_size: 100,
      } }))
      expect(journals.items.filter(x => [firstId, secondId].includes(x.source_id)).map(x => Number(x.amount_total))).toEqual([174,174])
    } finally {
      await api.dispose()
    }
  })
}
