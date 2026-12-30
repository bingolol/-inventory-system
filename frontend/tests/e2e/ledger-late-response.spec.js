import { test, expect } from '@playwright/test'
import { randomUUID } from 'node:crypto'
import { loadIsolatedRuntime } from '../support/isolated-runtime.js'

const runtime = loadIsolatedRuntime()

test('费用在原账已提交，切账后的晚到响应只提醒回原账核对', async ({ page }) => {
  await page.goto('/dashboard')
  const token = await page.evaluate(() => localStorage.getItem('auth_access_token'))
  const headers = {
    'X-Instance-ID': runtime.identity.instance_id, 'X-Operator': 'user', Authorization: 'Bearer ' + token,
  }
  const api = path => runtime.backend_url + '/api' + path
  const scope = book => ({ ...headers, 'X-Account-ID': String(book.id), 'X-Ledger-UID': book.ledger_uid })
  const create = async (name, suffix) => {
    const response = await page.request.post(api('/accounts'), { headers, data: {
      name, code: 'late-response-' + suffix, type: 'company', taxpayer_type: 'small_scale',
      urban_tax_rate_tier: 'county', initial_effective_date: '2026-01-01',
    } })
    expect(response.ok(), await response.text()).toBe(true)
    return response.json()
  }
  const original = await create('迟到回执原账', 'original')
  const target = await create('迟到回执新账', 'target')
  await page.goto('/expenses')
  await page.locator('.acct-sl').click()
  await page.getByRole('option',{name:original.name,exact:true}).click()
  await expect(page.locator('.side-nm-sub')).toHaveText(original.name)
  await page.getByRole('button', { name: '新增费用', exact: true }).click()
  const form = page.getByRole('dialog', { name: '新增费用' })
  const date = form.locator('.ff:has(> .fl:text-is("日期")) input')
  await date.fill('2026-08-01')
  await date.press('Tab')
  await form.getByPlaceholder('如 办公用品').fill('办公用品')
  await form.locator('.ff:has(> .fl:text-is("金额")) input').fill('58')
  const marker = '已在原账实际入账的迟到回执'
  await form.locator('textarea').fill(marker)

  let release, reportCommitted
  let postCount = 0
  const blocked = new Promise(resolve => { release = resolve })
  const committed = new Promise(resolve => { reportCommitted = resolve })
  await page.route('**/api/expenses', async route => {
    if (route.request().method() !== 'POST') return route.continue()
    postCount += 1
    const response = await route.fetch()
    reportCommitted({ status: response.status(), uid: route.request().headers()['x-ledger-uid'] })
    await blocked
    await route.fulfill({ response })
  })
  try {
    await form.getByRole('button', { name: '保存', exact: true }).click()
    expect(await committed).toEqual({ status: 200, uid: original.ledger_uid })

    // 已在真实后端提交，只延迟响应送到网页。另一个账不应看到旧记录或成功提示。
    // 保存的回执尚未到，模态留在原页面。用户先关闭窗口，再真实切账。
    await form.getByRole('button', {name:'取消',exact:true}).click()
    await expect(form).toBeHidden()
    await page.locator('.acct-sl').click()
    await page.getByRole('option', { name: target.name, exact: true }).click()
    await expect(page.locator('.side-nm-sub')).toHaveText(target.name)
    release()
    await expect(page.getByTestId('original-ledger-notice')).toContainText(/迟到回执原账.*核对.*不要重复提交/)
    await expect(page.getByText(marker, { exact: true })).toHaveCount(0)
    expect(postCount).toBe(1)
    const a = await page.request.get(api('/expenses'), { headers: scope(original) })
    const b = await page.request.get(api('/expenses'), { headers: scope(target) })
    expect(a.status()).toBe(200)
    expect(b.status()).toBe(200)
    const aRows = (await a.json()).items
    expect(aRows).toHaveLength(1)
    expect(Number(aRows[0].amount)).toBe(58)
    expect((await b.json()).items).toEqual([])
    await page.locator('.acct-sl').click()
    await page.getByRole('option',{name:original.name,exact:true}).click()
    await expect(page.locator('.side-nm-sub')).toHaveText(original.name)
    await expect(page.getByText(marker,{exact:true})).toBeVisible()
    await page.reload()
    await expect(page.getByText(marker,{exact:true})).toBeVisible()
    expect(postCount).toBe(1)
  } finally {
    release()
  }
})


async function ok(response) {
  expect(response.ok(), await response.text()).toBe(true)
  return response.json()
}
const api = path => runtime.backend_url + '/api' + path
const head = token => ({ 'X-Instance-ID':runtime.identity.instance_id, 'X-Operator':'user', Authorization:'Bearer '+token })
const scoped = (token,book) => ({...head(token),'X-Account-ID':String(book.id),'X-Ledger-UID':book.ledger_uid})
const tokenIn = page => page.evaluate(()=>localStorage.getItem('auth_access_token'))
async function makeBook(page,token,label) {
  const tag=randomUUID().slice(0,8)
  return ok(await page.request.post(api('/accounts'),{headers:head(token),data:{
    name:label+tag,code:'late-'+tag,type:'company',taxpayer_type:'small_scale',urban_tax_rate_tier:'city',
    initial_effective_date:'2026-01-01'
  }}))
}
async function choose(page,book) {
  await page.locator('.acct-sl').click()
  await page.getByRole('option',{name:book.name,exact:true}).click()
  await expect(page.locator('.side-nm-sub')).toHaveText(book.name)
}
async function fillExpense(page,amount,marker) {
  await page.getByRole('button',{name:'新增费用',exact:true}).click()
  const form=page.getByRole('dialog',{name:'新增费用'})
  const date=form.locator('.ff:has(> .fl:text-is("日期")) input')
  await date.fill('2026-08-01');await date.press('Tab')
  await form.getByPlaceholder('如 办公用品').fill('办公用品')
  await form.locator('.ff:has(> .fl:text-is("金额")) input').fill(amount)
  await form.locator('textarea').fill(marker)
  return form
}
async function loginFresh(page) {
  await page.goto('/login')
  await page.getByPlaceholder('用户名',{exact:true}).fill(runtime.username)
  await page.getByPlaceholder('密码',{exact:true}).fill(runtime.password)
  await page.getByRole('button',{name:'登 录',exact:true}).click()
  await expect(page.locator('.user-dropdown-trigger')).toContainText(runtime.username)
}

test.describe('每个会话独立实际登录',()=>{
test.use({storageState:{cookies:[],origins:[]}})

test('同名重新登录后，原窗口旧令牌实际401且不能用新会话自动重发费用',async({page})=>{
  await loginFresh(page)
  await page.goto('/expenses')
  const oldToken=await tokenIn(page)
  const oldRefresh=await page.evaluate(()=>localStorage.getItem('auth_refresh_token'))
  const book=await makeBook(page,oldToken,'会话原账')
  const other=await makeBook(page,oldToken,'会话新账')
  await page.reload()
  await choose(page,book)
  const initialDocument=await page.evaluate(()=>performance.timeOrigin)
  const marker='旧会话绝不能续发的独立费用'
  const form=await fillExpense(page,'83',marker)
  let begin, release, found, sent=0, refreshes=0
  const arrived=new Promise(r=>{begin=r})
  const gate=new Promise(r=>{release=r})
  const responseStatus=new Promise(r=>{found=r})
  page.on('request',request=>{if(request.method()==='POST'&&new URL(request.url()).pathname==='/api/auth/refresh')refreshes++})
  await page.route('**/api/expenses',async intercepted=>{
    if(intercepted.request().method()!=='POST')return intercepted.continue()
    sent++
    if(sent!==1)return intercepted.continue()
    expect(intercepted.request().headers()['authorization']).toBe('Bearer '+oldToken)
    begin()
    await gate
    const response=await intercepted.fetch()
    found(response.status())
    await intercepted.fulfill({response})
  })
  try{
    await form.getByRole('button',{name:'保存',exact:true}).click()
    await arrived
    await form.getByRole('button',{name:'取消',exact:true}).click()
    await expect(form).toBeHidden()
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
    await expect.poll(async()=>await tokenIn(page)).not.toBe(oldToken)
    const freshToken=await tokenIn(page)
    expect(freshToken).toBeTruthy()
    // 真正服务端已吊销本次旧登录；同名另一登录获得的token不能代替旧请求。
    expect((await page.request.get(api('/auth/me'),{headers:head(oldToken)})).status()).toBe(401)
    const revokedRefresh=await page.request.post(api('/auth/refresh'),{headers:head(oldToken),data:{refresh_token:oldRefresh}})
    expect(revokedRefresh.ok()).toBe(false)
    // 不重载文档，确保旧请求仍由同一个真实前端运行时接收，不能靠关闭网页丢掉它。
    await choose(page,other)
    expect(await page.evaluate(()=>performance.timeOrigin)).toBe(initialDocument)
    const browserOldResponse=page.waitForResponse(r=>new URL(r.url()).pathname==='/api/expenses'
      && r.request().method()==='POST' && r.status()===401)
    release()
    expect(await responseStatus).toBe(401)
    expect((await browserOldResponse).status()).toBe(401)
    await expect(page.locator('.side-nm-sub')).toHaveText(other.name)
    await expect(page.getByText(marker,{exact:true})).toHaveCount(0)
    await expect(page.getByTestId('original-ledger-notice')).toHaveCount(0)
    expect(sent).toBe(1)
    expect(refreshes).toBe(0)
    for(const account of [book,other]){
      const rows=await ok(await page.request.get(api('/expenses'),{headers:scoped(freshToken,account)}))
      expect(rows.items).toEqual([])
    }
  }finally{release()}
})
test('实际原账待确认卡延迟到达，切新账不展示原卡，回原账只查看并明确取消',async({page})=>{
  await loginFresh(page)
  const token=await tokenIn(page)
  const book=await makeBook(page,token,'确认原账')
  const other=await makeBook(page,token,'确认新账')
  const headers=scoped(token,book)
  const tag=randomUUID().slice(0,8)
  const customer=await ok(await page.request.post(api('/customers'),{headers,data:{
    name:'确认隔离客户'+tag,confirm_duplicate_name:false
  }}))
  const product=await ok(await page.request.post(api('/products'),{headers,data:{
    name:'确认隔离服务'+tag,sku:'CONFIRM-'+tag,category:'服务',unit:'项',track_inventory:false,min_stock:0,
    initial_stock:0,purchase_price:0,sale_price:246
  }}))
  const bank=await ok(await page.request.post(api('/bank-accounts'),{headers,data:{
    bank_name:'确认隔离银行'+tag,account_number:'FAKE-'+tag,balance:'0.00'
  }}))
  const id=x=>x.id??x.entity_id
  await page.reload()
  // 在选择原账之前截住真实旧账确认读取，确保新账看不到晚到卡。
  let release, found, holding=false, reads=0
  const gate=new Promise(r=>{release=r})
  const held=new Promise(r=>{found=r})
  await page.route('**/api/confirm/pending',async routed=>{
    if(routed.request().headers()['x-ledger-uid']!==book.ledger_uid||holding===false)return routed.continue()
    const response=await routed.fetch()
    const contents=await response.json()
    if(contents.pending.length){
      reads++
      found(contents.pending)
      await gate
    }
    await routed.fulfill({response})
  })
  holding=true
  const card=await page.request.post(api('/sales/no-invoice/with-company-receipt'),{headers,data:{
    sale:{customer_id:id(customer),business_date:'2026-06-05',idempotency_key:'actual-late-card-'+tag,
          items:[{product_id:id(product),quantity:1,gross_unit_price:'246.00'}]},
    receipt_date:'2026-06-05',bank_account_id:id(bank),amount:'246.00'
  }})
  expect(card.status(),await card.text()).toBe(202)
  const draft=await card.json()
  expect(draft.confirm_token).toBeTruthy()
  try{
    await choose(page,book)
    const realPending=await held
    expect(realPending.some(x=>x.confirm_token===draft.confirm_token)).toBe(true)
    await choose(page,other)
    holding=false
    const oldCardResponse=page.waitForResponse(r=>new URL(r.url()).pathname==='/api/confirm/pending'
      && r.request().headers()['x-ledger-uid']===book.ledger_uid)
    release()
    const oldCard=await (await oldCardResponse).json()
    expect(oldCard.pending.some(x=>x.confirm_token===draft.confirm_token)).toBe(true)
    await expect(page.locator('.side-nm-sub')).toHaveText(other.name)
    await expect(page.locator('.approval-card')).toHaveCount(0)
    const noOldCard=await ok(await page.request.get(api('/confirm/pending'),{headers:scoped(token,other)}))
    expect(noOldCard.pending).toEqual([])
    await choose(page,book)
    await expect(page.locator('.approval-card')).toContainText('246')
    expect(reads).toBeGreaterThanOrEqual(1)
    await page.getByRole('button',{name:'不允许',exact:true}).click()
    await expect(page.locator('.approval-card')).toHaveCount(0)
    expect((await ok(await page.request.get(api('/confirm/pending'),{headers}))).pending).toEqual([])
    for(const account of [book,other]){
      const h=scoped(token,account)
      expect((await ok(await page.request.get(api('/sales')+'?page_size=100',{headers:h}))).items).toEqual([])
      expect((await ok(await page.request.get(api('/receipts')+'?page_size=100',{headers:h}))).items).toEqual([])
    }
  }finally{holding=false;release()}
})
})
