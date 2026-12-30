
import {test, expect, chromium} from '@playwright/test'
import {randomUUID} from 'node:crypto'
import {join} from 'node:path'
import {loadIsolatedRuntime} from '../support/isolated-runtime.js'
import {createIsolatedApi} from '../support/isolated-api.js'

const runtime=loadIsolatedRuntime()
// One manual trace for each independent Chromium lifetime.
test.use({trace:'off'})
async function payload(response) {
  expect(response.ok(), await response.text()).toBe(true)
  return response.json()
}
const recordedId = entity => entity.id ?? entity.entity_id
async function isolatedLedger(api, tag) {
  return payload(await api.post('/api/accounts', {data: {
    name:'无票恢复独立测试账 '+tag, code:'QA-RECOVERY-'+tag, type:'company',
    taxpayer_type:'small_scale', urban_tax_rate_tier:'city', initial_effective_date:'2026-01-01',
  }}))
}
async function selectLedger(page, ledger) {
  await page.locator('.side-acct .el-select').click()
  await page.getByRole('option',{name:ledger.name,exact:true}).click()
  await expect(page.locator('.side-acct')).toContainText(ledger.name)
}

test('无票销售执行后响应丢失，真正关闭浏览器再打开仍读回唯一原单', async () => {
  test.setTimeout(65_000)
  const tag = randomUUID().slice(0,8)
  const cfg = { headless:true, viewport:{width:1440,height:900},
    extraHTTPHeaders:{ 'X-Instance-ID':runtime.identity.instance_id } }
  const profile = join(runtime.workspace, 'no-invoice-restart-profile-' + tag)
  const api = await createIsolatedApi(runtime, '持久回执关闭与重开，只造合成账')
  const ledger = await isolatedLedger(api, tag)
  expect(ledger?.ledger_uid).toBeTruthy()
  const headers = {'X-Ledger-UID':ledger.ledger_uid, 'X-Account-ID':String(ledger.id)}
  const name = '关闭重开测试客户 ' + tag
  const sku = 'QA-G09-' + tag
  const customer = await payload(await api.post('/api/customers', {headers,data:{name,confirm_duplicate_name:false}}))
  await payload(await api.post('/api/products', {headers,data:{
    name:'仅合成重开服务 '+tag, sku, category:'服务', unit:'项', track_inventory:false,
    min_stock:0,initial_stock:0,purchase_price:0,sale_price:182,
  }}))
  const all = async()=>payload(await api.get('/api/sales', {headers, params:{
    customer_id:recordedId(customer),include_receivable:true,page_size:100,
  }}))
  const ep = runtime.frontend_url
  const base = '/api/sales/no-invoice/attempt'
  const isExecute = url => url.pathname.startsWith(base+'/') && url.pathname.endsWith('/execute')
  const open = async page => {
    await page.goto(ep + '/sales-customers')
    await expect(page.locator('.side-acct')).toContainText(ledger.name)
    await page.getByRole('tabpanel', {name:'销售',exact:true})
      .getByRole('button',{name:'新建无票销售',exact:true}).click()
    return page.getByRole('dialog',{name:'新建无票销售',exact:true})
  }
  const fill = async (page, dialog) => {
    await dialog.locator('.items-block .el-select').click()
    await page.getByRole('option').filter({hasText:sku}).click()
    await dialog.locator('.el-form-item').filter({hasText:'客户（可空=散客）'}).locator('.el-select').click()
    await page.getByRole('option',{name,exact:true}).click()
    const date = dialog.locator('.el-form-item').filter({hasText:'销售日期'}).locator('input')
    await date.fill('2026-06-05')
    await date.press('Tab')
    await dialog.getByRole('textbox',{name:'备注',exact:true}).fill('同一次原次-'+tag)
    const price = dialog.locator('.items-block .el-input-number input').nth(1)
    await price.fill('182')
    await price.press('Tab')
    await expect(dialog.locator('.items-total')).toContainText('¥182.00')
  }
  let context
  try {
    context = await chromium.launchPersistentContext(profile,cfg)
    await context.tracing.start({screenshots:true,snapshots:true,sources:true})
    const page = context.pages()[0] ?? await context.newPage()
    await page.goto(ep+'/login')
    await page.getByPlaceholder('用户名',{exact:true}).fill(runtime.username)
    await page.getByPlaceholder('密码',{exact:true}).fill(runtime.password)
    const authResponse = page.waitForResponse(r=>new URL(r.url()).pathname==='/api/auth/login')
    await page.locator('button[type=submit]').click()
    await payload(await authResponse)
    await page.waitForURL(u=>u.pathname!='/login')
    await selectLedger(page, ledger)
    const dialog = await open(page)
    await fill(page,dialog)
    let committed = false, mark
    const writeDone = new Promise(res=>{mark=res})
    await page.route(url=>url.pathname===base, async route=>{
      if (committed && route.request().method()==='GET') {
        await route.abort('failed')
      } else {
        await route.continue()
      }
    })
    await page.route(isExecute, async route=>{
      const first = await payload(await route.fetch())
      committed = true
      mark(first.attempt.receipt)
      await route.abort('failed')
    })
    await dialog.getByRole('button',{name:'提交',exact:true}).click()
    const receipt = await writeDone
    await expect(dialog.getByText(/无法查询原次登记/)).toBeVisible()
    expect((await all()).items.map(x=>x.id)).toEqual([receipt.order_id])
    await page.screenshot({path:join(runtime.output_dir,'before-chromium-close.png')})
    await context.tracing.stop({path:join(runtime.output_dir,'before-chromium-close.trace.zip')})
    await context.close()
    context = null

    context = await chromium.launchPersistentContext(profile,cfg)
    await context.tracing.start({screenshots:true,snapshots:true,sources:true})
    const reopened = await context.newPage()
    const writes=[]
    reopened.on('request',req=>{
      if (req.method()==='POST' && isExecute(new URL(req.url()))) writes.push(req.url())
    })
    const recovered = await open(reopened)
    await expect(recovered.getByText(/沿用原单/)).toContainText(receipt.order_no)
    await expect(recovered.getByRole('button',{name:'提交',exact:true})).toHaveCount(0)
    expect((await all()).items.map(x=>x.id)).toEqual([receipt.order_id])
    expect(writes).toHaveLength(0)
    await reopened.screenshot({path:join(runtime.output_dir,'reopen-original-receipt.png')})
    await context.tracing.stop({path:join(runtime.output_dir,'reopen-original-receipt.trace.zip')})
  } finally {
    if(context) await context.close()
    await api.dispose()
  }
})


test('两个实际浏览器进程竞争同一未决槽，已过账进程强退后另一进程读回原单',async()=>{
  test.setTimeout(75_000)
  const tag = randomUUID().slice(0,8)
  const api = await createIsolatedApi(runtime, '双浏览器进程，只验证原次回执')
  const ledger = await isolatedLedger(api, tag)
  expect(ledger?.ledger_uid).toBeTruthy()
  const headers={'X-Ledger-UID':ledger.ledger_uid, 'X-Account-ID':String(ledger.id)}
  const clientOptions = {
    storageState:runtime.auth_state,
    extraHTTPHeaders:{'X-Instance-ID':runtime.identity.instance_id},
  }
  const name='独立竞争用客户 '+tag, sku='NOINV-PROCESSES-'+tag
  const client=await payload(await api.post('/api/customers',{headers,data:{name,confirm_duplicate_name:false}}))
  const product=await payload(await api.post('/api/products',{headers,data:{
    name:'合成竞争服务 '+tag,sku,category:'服务',unit:'项',track_inventory:false,
    min_stock:0,initial_stock:0,purchase_price:0,sale_price:175,
  }}))
  const route = '/api/sales/no-invoice/attempt'
  const getSales = ()=>api.get('/api/sales',{headers, params:{customer_id:recordedId(client),include_receivable:true,page_size:100}}).then(payload)
  async function launch() {
    // Playwright's own loopback endpoint and uniquely owned child handle, never a user browser.
    const process = await chromium.launchServer({headless:true,host:'127.0.0.1'})
    const browser = await chromium.connect(process.wsEndpoint())
    const context = await browser.newContext(clientOptions)
    return {process,browser,context}
  }
  let a,b
  try {
    a=await launch(); b=await launch()
    expect(a.process.process().pid).not.toBe(b.process.process().pid)
    const auth=await api.get('/api/auth/me').then(payload)
    expect(auth.username).toBeTruthy()
    const getScopeHeaders=async page=>{
      await page.goto(runtime.frontend_url + '/sales-customers')
      await selectLedger(page, ledger)
      const token=await page.evaluate(()=>localStorage.getItem('auth_access_token'))
      expect(token).toBeTruthy()
      return {'Authorization':'Bearer '+token,'X-Instance-ID':runtime.identity.instance_id,
        'X-Account-ID':String(ledger.id),'X-Ledger-UID':ledger.ledger_uid,'X-Operator':'user'}
    }
    const pages=await Promise.all([a.context.newPage(),b.context.newPage()])
    const identities=await Promise.all(pages.map(getScopeHeaders))
    const data = side => ({
      customer_id:recordedId(client), business_date:'2026-06-05', payment_status:'unpaid',
      notes:'独立窗口'+side, idempotency_key:'client-cannot-mint-'+side+'-'+tag,
      items:[{product_id:recordedId(product),quantity:1,gross_unit_price:'175.00'}],
    })
    const reserves=await Promise.all(pages.map((page,side)=>page.request.post(runtime.backend_url+route,{
      headers:identities[side],data:data(side),
    }).then(payload)))
    expect(reserves.filter(x=>x.created)).toHaveLength(1)
    expect(reserves[0].attempt.attempt_id).toBe(reserves[1].attempt.attempt_id)
    expect((await getSales()).total).toBe(0)
    const winIndex=reserves[0].created?0:1, otherIndex=1-winIndex
    const browserToCrash=winIndex===0?a:b
    const path=route+'/'+reserves[winIndex].attempt.attempt_id+'/execute'
    const winningPage=pages[winIndex]
    const winningHttp=identities[winIndex]
    let mark,unblock
    const committed=new Promise(res=>{mark=res}), hold=new Promise(res=>{unblock=res})
    await winningPage.route(url=>url.pathname===path,async intercepted=>{
      try {
        const serverReceipt=await payload(await intercepted.fetch())
        mark(serverReceipt.attempt.receipt)
        await hold
      } finally {
        await intercepted.abort('failed').catch(()=>{})
      }
    })
    const transport=winningPage.evaluate(({url,headers})=>fetch(url,{method:'POST',headers}).then(r=>r.status),{url:path,headers:winningHttp}).catch(()=>null)
    let observed
    try {
      observed=await committed
      expect((await getSales()).items.map(x=>x.id)).toEqual([observed.order_id])
      await browserToCrash.process.kill()
    } finally { unblock() }
    await transport
    const other=pages[otherIndex]
    await other.reload()
    await other.getByRole('tabpanel',{name:'销售',exact:true})
      .getByRole('button',{name:'新建无票销售',exact:true}).click()
    await expect(other.getByRole('dialog',{name:'新建无票销售',exact:true}).getByText(/沿用原单/))
      .toContainText(observed.order_no)
    expect((await getSales()).items.map(x=>x.id)).toEqual([observed.order_id])
  } finally{
    if(a)await a.process.close().catch(()=>{})
    if(b)await b.process.close().catch(()=>{})
    await api.dispose()
  }
})
