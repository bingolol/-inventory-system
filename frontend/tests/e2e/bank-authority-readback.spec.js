import { test, expect } from '@playwright/test'
import { randomUUID } from 'node:crypto'
import { join } from 'node:path'
import { loadIsolatedRuntime } from '../support/isolated-runtime.js'
import { createIsolatedApi } from '../support/isolated-api.js'

const runtime = loadIsolatedRuntime()
const data = async response => {
  expect(response.ok(), await response.text()).toBe(true)
  return response.json()
}
const id = entity => entity.id ?? entity.entity_id

test('银行来源能力与原收款单一致，冲红已入账但读回失败时只重读不重写', async ({page}) => {
  const api = await createIsolatedApi(runtime, '银行来源独立验证')
  const tag = randomUUID().slice(0, 8)
  try {
    const company = await data(await api.post('/api/accounts', {data:{
      name:'银行独立账'+tag, code:'BANK-AUTH-'+tag, type:'company',
      taxpayer_type:'small_scale', urban_tax_rate_tier:'city', initial_effective_date:'2026-01-01',
    }}))
    const other = await data(await api.post('/api/accounts', {data:{
      name:'其他独立账'+tag, code:'BANK-AUTH-OTHER-'+tag, type:'company',
      taxpayer_type:'small_scale', urban_tax_rate_tier:'city', initial_effective_date:'2026-01-01',
    }}))
    const headers = {'X-Account-ID':String(company.id), ...(company.ledger_uid ? {'X-Ledger-UID':company.ledger_uid} : {})}
    const name = '合成独立银行'+tag
    const bank = await data(await api.post('/api/bank-accounts', {headers,data:{
      bank_name:name,account_number:'AUTH-'+tag,balance:'0.00'
    }}))
    const bankId=id(bank), description='合成未认领流水'+tag
    const raw=await data(await api.post('/api/bank-transactions', {headers,data:{
      bank_account_id:bankId,transaction_type:'inflow',amount:'127.00',transaction_date:'2026-06-05T00:00:00',description,
    }}))
    const customer=await data(await api.post('/api/customers',{headers,data:{
      name:'合成客户'+tag,confirm_duplicate_name:false
    }}))
    const product=await data(await api.post('/api/products',{headers,data:{
      name:'合成服务'+tag,sku:'T3-'+tag,category:'服务',unit:'项',track_inventory:false,min_stock:0,
      initial_stock:0,purchase_price:0,sale_price:73
    }}))
    const order=await data(await api.post('/api/sales/no-invoice',{headers,data:{
      customer_id:id(customer),business_date:'2026-06-05',payment_status:'unpaid',idempotency_key:'t3-bank-'+tag,
      items:[{product_id:id(product),quantity:1,gross_unit_price:'73.00'}]
    }}))
    const receipted=await data(await api.post('/api/receipts',{headers,data:{
      receipt_type:'sale',related_entity_type:'sale_order',related_entity_id:order.data.sale_id,
      amount:'73.00',receipt_method:'company',receipt_date:'2026-06-05T00:00:00',bank_account_id:bankId,
    }}))
    const receiptId=id(receipted)
    const txs=()=>api.get('/api/bank-transactions',{headers,params:{bank_account_id:bankId,page_size:100}}).then(data)
    const before=await txs()
    expect(before.total).toBe(2)
    const original=before.items.find(x=>x.id===id(raw))
    const linked=before.items.find(x=>x.source_authority.source_refs.some(y=>y.entity_type==='receipt'&&y.entity_id===receiptId))
    expect(original.source_authority.status).toBe('unclaimed')
    expect(original.source_authority.actions.reverse.allowed).toBe(true)
    expect(linked.source_authority.status).toBe('linked_document')
    expect(linked.source_authority.actions.reverse.allowed).toBe(false)
    await page.goto('/bank-accounts')
    await page.locator('.side-acct .el-select').click()
    await page.getByRole('option',{name:company.name,exact:true}).click()
    await expect(page.locator('.side-acct')).toContainText(company.name)
    const row = page.locator('table.tbl tr').filter({hasText:description})
    const fromReceipt = page.locator('table.tbl tr').filter({hasText:'收款单 #'+ receiptId})
    const balance = page.locator('.stat-mini').filter({hasText:name}).locator('.stat-mini-value')
    const inflow = page.locator('.stat-mini').filter({hasText:'累计收入'}).locator('.stat-mini-value')
    const outflow = page.locator('.stat-mini').filter({hasText:'累计支出'}).locator('.stat-mini-value')
    await expect(balance).toHaveText('200.00')
    await expect(inflow).toHaveText('200.00')
    await expect(outflow).toHaveText('0.00')
    await expect(fromReceipt.getByTestId('bank-source-status')).toHaveText('来自原业务单据')
    for (const action of ['reverse','recognize','repayment']) await expect(fromReceipt.getByTestId('action-'+action)).toHaveCount(0)
    await expect(fromReceipt.getByRole('link',{name:'去原单：收款单 #'+receiptId,exact:true})).toBeVisible()
    await expect(row.getByTestId('action-reverse')).toBeVisible()
    let reversed = false, accountReads=0, txReads=0, writes=0
    const reversePath = '/api/bank-transactions/'+id(raw)+'/reverse'
    await page.route(url=>url.pathname===reversePath,async intercepted=>{
      if(intercepted.request().method()!=='POST') return intercepted.continue()
      writes++
      const response=await intercepted.fetch()
      expect(response.ok(),await response.text()).toBe(true)
      reversed=true
      await intercepted.fulfill({response})
    })
    await page.route(url=>url.pathname==='/api/bank-accounts',async intercepted=>{
      if(reversed&&intercepted.request().method()==='GET'){
        accountReads++
        if(accountReads===1)return intercepted.abort('failed')
      }
      await intercepted.continue()
    })
    await page.route(url=>url.pathname==='/api/bank-transactions',async intercepted=>{
      if(reversed&&intercepted.request().method()==='GET')txReads++
      await intercepted.continue()
    })
    await row.getByTestId('action-reverse').click()
    await page.locator('.el-popconfirm').getByRole('button',{name:'确定',exact:true}).click()
    await expect(page.getByTestId('bank-tx-load-error')).toContainText('待刷新')
    await expect(page.locator('table.tbl')).toHaveCount(0)
    await expect(balance).toHaveCount(0)
    expect(writes).toBe(1)
    expect((await txs()).total).toBe(3)
    await page.screenshot({path:join(runtime.output_dir,'bank-readback-pending.png')})
    await page.getByTestId('bank-tx-load-error').getByRole('button',{name:'重新读取',exact:true}).click()
    await expect(balance).toHaveText('73.00')
    await expect(inflow).toHaveText('200.00')
    await expect(outflow).toHaveText('127.00')
    await expect(row.getByTestId('bank-source-status')).toHaveText('已冲红')
    await expect(row.getByTestId('action-reverse')).toHaveCount(0)
    expect(writes).toBe(1)
    expect(accountReads).toBeGreaterThanOrEqual(2)
    expect(txReads).toBeGreaterThanOrEqual(1)
    const after=await txs()
    expect(after.total).toBe(3)
    expect(after.items.filter(x=>x.source_authority.status==='reversal')).toHaveLength(1)
    await fromReceipt.getByRole('link',{name:'去原单：收款单 #'+receiptId,exact:true}).click()
    const focus=page.getByTestId('fund-source-focus')
    await expect(focus).toContainText('原收款单 #'+receiptId)
    await expect(focus).toContainText('73.00')
    await expect(focus).toContainText('已按当前账套、原单编号读取记录')
    await page.screenshot({path:join(runtime.output_dir,'bank-proven-source-navigation.png')})
    const reads = []
    page.on('request', request=>{if(request.method()==='GET' && new URL(request.url()).pathname==='/api/receipts/'+receiptId)reads.push(request.url())})
    await page.locator('.side-acct .el-select').click()
    await page.getByRole('option',{name:other.name,exact:true}).click()
    await expect(page.locator('.side-acct')).toContainText(other.name)
    await expect(focus).toContainText('原单链接已失效')
    await expect(focus).not.toContainText('73.00')
    expect(reads).toEqual([])
    expect(writes).toBe(1)
  }finally{await api.dispose()}
})
