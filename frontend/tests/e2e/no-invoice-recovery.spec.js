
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


for (const sale of [true, false]) {
  const type = sale ? '销售' : '采购'
  const root = sale ? '/api/sales' : '/api/purchases'
  const route = sale ? '/sales-customers' : '/supply-chain'
  test(`已冲红无票${type}的原回执与当前状态分开显示，重开窗口不重放`, async ({ page, browser }) => {
    const api = await createIsolatedApi(runtime, '无票冲红独立账本')
    const tag = randomUUID().slice(0, 8)
    const date = '2026-06-05'
    let context
    try {
      const company = await payload(await api.post('/api/accounts', {data: {
        code: 'QA-CANCEL-' + tag, name: '冲红独立测试账' + tag,
        type: 'company', taxpayer_type: 'small_scale', urban_tax_rate_tier: 'city',
        initial_effective_date: '2026-01-01',
      }}))
      const headers = {'X-Account-ID': String(company.id), 'X-Ledger-UID': company.ledger_uid}
      const partner = await payload(await api.post(sale ? '/api/customers' : '/api/suppliers', {
        headers, data: {name: '冲红独立对手方' + tag, confirm_duplicate_name: false},
      }))
      const product = await payload(await api.post('/api/products', {headers, data: {
        name: '冲红独立测试品' + tag, sku: 'QA-CANCEL-' + tag, category: sale ? '服务' : '商品',
        unit: '件', track_inventory: !sale, purchase_price: 45, sale_price: 174,
        initial_stock: 0, min_stock: 0,
      }}))
      const base = root + '/no-invoice/attempt'
      const data = {
        [sale ? 'customer_id' : 'supplier_id']: id(partner), business_date: date, payment_status: 'unpaid',
        idempotency_key: 'cancelled-original-' + tag, notes: '原独立合成事实',
        items: [{product_id: id(product), quantity: 1, [sale ? 'gross_unit_price' : 'unit_price']: '174.00'}],
        ...(!sale ? {purpose: 'resale', payment_method: 'company'} : {}),
      }
      const staged = (await payload(await api.post(base, {headers, data}))).attempt
      const first = (await payload(await api.post(base + '/' + staged.attempt_id + '/execute', {headers}))).attempt.receipt
      expect(first.total_price).not.toBeNull()
      expect(first.current.posting_status).toBe('posted')

      async function open(target) {
        await target.goto(route)
        await target.locator('.side-acct .el-select').click()
        await target.getByRole('option', {name: company.name, exact: true}).click()
        await expect(target.locator('.side-acct')).toContainText(company.name)
        await target.getByRole('tabpanel', {name: type, exact: true}).getByRole('button', {
          name: '新建无票' + type, exact: true,
        }).click()
        return target.getByRole('dialog', {name: '新建无票' + type, exact: true})
      }
      const originalDialog = await open(page)
      await expect(originalDialog.getByTestId('no-invoice-current-state')).toContainText('已过账')
      const originalStorage = await page.context().storageState()
      await page.close()

      await payload(await api.post(root + '/' + first.order_id + '/cancel', {headers}))
      const state = (await payload(await api.get(base, {headers}))).attempt
      expect(state.attempt_id).toBe(staged.attempt_id)
      expect(state.receipt.order_id).toBe(first.order_id)
      expect(state.receipt.total_price).toBe(first.total_price)
      expect(state.receipt.tax_amount).toBe(first.tax_amount)
      expect(state.receipt.current.posting_status).toBe('reversed')
      expect(state.receipt.current.reversal_move_ids).toHaveLength(1)
      const movements = () => api.get('/api/finance/journal/moves', {headers, params:{page_size:100}})
      const beforeMoves = (await payload(await movements())).items
      expect(beforeMoves).toHaveLength(2)

      context = await browser.newContext({storageState: originalStorage})
      const secondPage = await context.newPage()
      const writes = []
      secondPage.on('request', request => {
        if (request.method() === 'POST' && new URL(request.url()).pathname.startsWith(base)) writes.push(request.url())
      })
      const dialog = await open(secondPage)
      await expect(dialog.getByTestId('no-invoice-result-status')).toContainText(first.order_no)
      await expect(dialog.getByTestId('no-invoice-result-status')).toContainText('174.00')
      await expect(dialog.getByTestId('no-invoice-current-state')).toContainText('已冲红')
      await expect(dialog.getByText('原凭证已冲红，历史成功回执不代表本单现在仍然入账。')).toBeVisible()
      await expect(dialog.getByRole('button', { name: '提交', exact:true })).toHaveCount(0)
      await expect(dialog.getByRole('button', { name: '已核对原单，另记一笔', exact:true })).toBeVisible()
      await secondPage.screenshot({path:join(runtime.output_dir, (sale ? 'sale' : 'purchase') + '-reversed-original.png')})
      expect(writes).toEqual([])
      expect((await payload(await movements())).items).toEqual(beforeMoves)
    } finally {
      if (context) await context.close()
      await api.dispose()
    }
  })
}

test('重新登录恢复个人垫付采购，核对原业务日期与实际垫付日后只执行原次一次', async ({ page }) => {
  test.setTimeout(60_000)
  const api = await createIsolatedApi(runtime, '垫付恢复独立合成账')
  const tag = randomUUID().slice(0,8)
  const purchasePath = '/api/purchases/no-invoice/attempt'
  const businessDate = '2026-08-01', advanceDate = '2026-08-06'
  const advancerName = '测试实际垫付人-' + tag
  try {
    const book = await payload(await api.post('/api/accounts',{data:{
      name:'垫付恢复测试账 '+tag, code:'QA-ADV-RECOVERY-'+tag, type:'company',
      taxpayer_type:'small_scale',urban_tax_rate_tier:'city',initial_effective_date:'2026-01-01',
    }}))
    const ledgerHeaders={'X-Account-ID':String(book.id),'X-Ledger-UID':book.ledger_uid}
    const supplier=await payload(await api.post('/api/suppliers',{headers:ledgerHeaders,data:{
      name:'合成采购供应商 '+tag,confirm_duplicate_name:false,
    }}))
    const product=await payload(await api.post('/api/products',{headers:ledgerHeaders,data:{
      sku:'QA-ADV-RECOVERY-'+tag,name:'合成墨盒 '+tag,category:'商品',unit:'件',
      track_inventory:true,purchase_price:66,sale_price:90,initial_stock:0,min_stock:0,
    }}))
    const selectBook = async () => {
      await page.locator('.side-acct .el-select').click()
      await page.getByRole('option',{name:book.name,exact:true}).click()
      await expect(page.locator('.side-acct')).toContainText(book.name)
    }
    const headersForPage=async()=>{
      const access=await page.evaluate(()=>localStorage.getItem('auth_access_token'))
      expect(access).toBeTruthy()
      return {...ledgerHeaders,Authorization:'Bearer '+access,'X-Operator':'user',
        'X-Instance-ID':runtime.identity.instance_id}
    }
    await page.goto('/supply-chain')
    await selectBook()
    const originalHeaders=await headersForPage()
    const staged=await payload(await page.request.post(runtime.backend_url+purchasePath,{
      headers:originalHeaders,data:{
        supplier_id:id(supplier),business_date:businessDate,advance_date:advanceDate,
        advancer_name:advancerName,purpose:'resale',payment_method:'private_advance',payment_status:'paid',
        items:[{product_id:id(product),quantity:2,unit_price:'66.00'}],idempotency_key:'original-'+tag,
      },
    }))
    expect(staged.attempt.state).toBe('reserved')
    expect(staged.attempt.review).toMatchObject({business_date:businessDate,advancer_name:advancerName,
      advance_date:advanceDate,payment_status:'paid'})
    const executePath=purchasePath+'/'+staged.attempt.attempt_id+'/execute'

    await page.locator('.user-dropdown-trigger').click()
    const loggedOut=page.waitForResponse(r=>new URL(r.url()).pathname==='/api/auth/logout'&&r.request().method()==='POST')
    await page.getByText('🚪 退出登录',{exact:true}).click()
    expect((await loggedOut).ok()).toBe(true)
    await page.getByPlaceholder('用户名',{exact:true}).fill(runtime.username)
    await page.getByPlaceholder('密码',{exact:true}).fill(runtime.password)
    const login=page.waitForResponse(r=>new URL(r.url()).pathname==='/api/auth/login'&&r.request().method()==='POST')
    await page.getByRole('button',{name:'登 录',exact:true}).click()
    expect((await login).ok()).toBe(true)
    await expect(page.locator('.user-dropdown-trigger')).toContainText(runtime.username)
    await page.goto('/supply-chain')
    await selectBook()
    const currentHeaders=await headersForPage()
    expect(currentHeaders.Authorization).not.toBe(originalHeaders.Authorization)
    const recovered=await payload(await page.request.get(runtime.backend_url+purchasePath,{headers:currentHeaders}))
    expect(recovered.attempt.scope_state).toBe('session_changed')
    expect(recovered.attempt.attempt_id).toBe(staged.attempt.attempt_id)
    expect(recovered.attempt.review_fingerprint).toBe(staged.attempt.review_fingerprint)

    const requests=[]
    page.on('request',request=>{
      if(new URL(request.url()).pathname===executePath&&request.method()==='POST')requests.push(request.url())
    })
    const reads=async path=>payload(await page.request.get(runtime.backend_url+path,{headers:currentHeaders}))
    const purchases=()=>reads('/api/purchases')
    const advances=()=>reads('/api/personal-advances')
    expect((await purchases()).items).toEqual([])
    expect((await advances()).items).toEqual([])
    await page.getByRole('tabpanel',{name:'采购',exact:true})
      .getByRole('button',{name:'新建无票采购',exact:true}).click()
    const dialog=page.getByRole('dialog',{name:'新建无票采购',exact:true})
    const recovery=dialog.getByTestId('no-invoice-recovery')
    await recovery.getByText('查看原次单据',{exact:true}).click()
    const lines=['原业务日期：'+businessDate,'实际垫付人：'+advancerName,
      '实际垫付日期：'+advanceDate,'供应商实际收款状态：已全额付清供应商']
    for(const line of lines)await expect(recovery).toContainText(line)
    const retry=dialog.getByRole('button',{name:'核对原次或重试原单',exact:true})
    const box=page.locator('.el-message-box')
    await retry.click()
    await expect(box).toBeVisible()
    for(const line of lines)await expect(box).toContainText(line)
    await box.getByRole('button',{name:'取消',exact:true}).click()
    expect(requests).toHaveLength(0)
    expect((await purchases()).items).toEqual([])
    expect((await advances()).items).toEqual([])

    await retry.click()
    await expect(box).toBeVisible()
    const confirmed=page.waitForResponse(r=>new URL(r.url()).pathname===executePath&&r.request().method()==='POST')
    await box.getByRole('button',{name:'重新确认原次',exact:true}).click()
    const result=await payload(await confirmed)
    expect(result.attempt.state).toBe('committed')
    expect(requests).toHaveLength(1)
    const params=new URL(requests[0]).searchParams
    expect(params.get('reconfirm_original')).toBe('true')
    expect(params.get('review_fingerprint')).toBe(staged.attempt.review_fingerprint)
    const order=result.attempt.receipt
    expect(order.personal_advance).toMatchObject({advancer_name:advancerName,advance_date:advanceDate,amount:'132.00'})
    expect((await purchases()).items.map(item=>item.id)).toEqual([order.order_id])
    const actualAdvance=(await advances()).items
    expect(actualAdvance.map(item=>item.id)).toEqual([order.personal_advance.advance_id])
    expect(actualAdvance[0].advancer_name).toBe(advancerName)
    expect(actualAdvance[0].advance_date.slice(0,10)).toBe(advanceDate)
    await expect(dialog.getByTestId('no-invoice-result-status')).toContainText(order.order_no)
  }finally{await api.dispose()}
})
