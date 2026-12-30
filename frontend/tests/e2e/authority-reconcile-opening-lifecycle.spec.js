import {test,expect} from '@playwright/test'
import {randomUUID} from 'node:crypto'
import {loadIsolatedRuntime} from '../support/isolated-runtime'
import {createIsolatedApi} from '../support/isolated-api'
const runtime=loadIsolatedRuntime(),period='2026-03'
const data=async response=>{expect(response.ok(),await response.text()).toBe(true);return response.json()}
const id=x=>x.id??x.entity_id??x.statement_id
async function fixture(label){
 const api=await createIsolatedApi(runtime,'合成'+label)
 const tag=randomUUID().slice(0,8),book=await data(await api.post('/api/accounts',{data:{code:label+tag,name:'合成'+label+tag,type:'company',taxpayer_type:'small_scale',urban_tax_rate_tier:'city',initial_effective_date:'2026-01-01'}}))
 const headers={'X-Account-ID':String(book.id),'X-Ledger-UID':book.ledger_uid,'X-Ledger-Revision':String(book.lifecycle_revision)}
 expect(book.lifecycle_revision).toBeGreaterThan(0)
 const bank=name=>api.post('/api/bank-accounts',{headers,data:{bank_name:name,account_number:'QA-'+randomUUID().slice(0,8),balance:'0.00'}}).then(data)
 const get=(path,params)=>api.get(path,{headers,params}).then(data)
 const post=(path,body)=>api.post(path,{headers,data:body}).then(data)
 return{api,tag,book,headers,bank,get,post}
}
async function select(page,book){
 await page.locator('.side-acct .el-select').click()
 await page.getByRole('option',{name:book.name,exact:true}).click()
 await expect(page.locator('.side-acct')).toContainText(book.name)
}
async function pick(page,target,label){
 const combo=target.getByRole('combobox')
 await target.click()
 await expect(combo).toHaveAttribute('aria-expanded','true')
 const controls=await combo.getAttribute('aria-controls')
 expect(controls).toBeTruthy()
 await page.locator('[id="'+controls+'"]').getByRole('option',{name:label}).click()
}
test('双银行与同户两原件实际独立，页面只按明确账户/原件对账',async({page})=>{
 const f=await fixture('对账选择')
 try{
   const a=await f.bank('甲银行'),b=await f.bank('乙银行')
   await f.post('/api/opening-balances',{date:'2026-01-01',cash_balance:'0',bank_balance:'30.00',accounts_receivable:'0',inventory_value:'0',
     fixed_assets_original:'0',accumulated_depreciation:'0',intangible_assets_original:'0',accumulated_amortization:'0',accounts_payable:'0',
     tax_payable:'0',long_term_borrowings:'0',paid_in_capital:'30.00',retained_earnings:'0',force:false,
     bank_items:[{bank_account_id:id(a),amount:'10.00'},{bank_account_id:id(b),amount:'20.00'}]})
   for(const [bank,amount] of [[a,'90.00'],[b,'180.00']])await f.post('/api/bank/entry',{bank_account_id:id(bank),entry_type:'interest_income',amount,transaction_date:'2026-03-05',description:'合成利息'})
   const statement=(bank,amount,label)=>f.post('/api/bank/statement',{bank_account_id:id(bank),period_start:'2026-03-01',period_end:'2026-03-31',
     opening_balance:id(bank)===id(a)?'10.00':'20.00',closing_balance:amount,basis_source_type:'system_query',basis_source_detail:'合成已确认原始依据'+label,basis_confirmed:true,
     lines:[{transaction_date:'2026-03-05',amount:(Number(amount)-(id(bank)===id(a)?10:20)).toFixed(2),description:'合成利息'+label}]})
   const first=await statement(a,'100.00','甲1'),different=await statement(a,'110.00','甲2'),second=await statement(b,'200.00','乙1')
   const read=(bank,stmt)=>f.get('/api/bank/reconciliation',{period,bank_account_id:id(bank),...(stmt?{statement_id:id(stmt)}:{})})
   await page.goto('/bank-reconcile?period='+period);await select(page,f.book)
   const run=page.getByRole('button',{name:'执行对账',exact:true}),bankSel=page.getByTestId('reconcile-bank-select')
   await expect(run).toBeDisabled()
   await pick(page,bankSel,/乙银行/)
   await expect(run).toBeEnabled()
   let wire=page.waitForResponse(r=>new URL(r.url()).pathname==='/api/bank/reconcile'&&r.request().method()==='POST')
   await run.click();let res=await wire;expect(res.ok(),await res.text()).toBe(true)
   let params=new URL(res.url()).searchParams
   expect(params.get('bank_account_id')).toBe(String(id(b)));expect(params.get('statement_id')).toBe(String(id(second)))
   expect(await read(b,second)).toMatchObject({exists:true,statement_id:id(second),book_balance_scope:'bank_account',book_balance:200,statement_balance:200})
   expect((await read(a)).exists).toBe(false)
   await pick(page,bankSel,/甲银行/)
   await expect(page.getByTestId('reconcile-statement-select')).toBeVisible()
   await expect(run).toBeDisabled()
   await pick(page,page.getByTestId('reconcile-statement-select'),new RegExp('#'+id(different)+' ·'))
   await expect(run).toBeEnabled()
   wire=page.waitForResponse(r=>new URL(r.url()).pathname==='/api/bank/reconcile'&&r.request().method()==='POST')
   await run.click();res=await wire;expect(res.ok(),await res.text()).toBe(true);params=new URL(res.url()).searchParams
   expect(params.get('bank_account_id')).toBe(String(id(a)));expect(params.get('statement_id')).toBe(String(id(different)))
   const saved=await read(a,different)
   expect(saved).toMatchObject({exists:true,statement_id:id(different),book_balance_scope:'bank_account',book_balance:100,statement_balance:110})
   expect(id(first)).not.toBe(id(different))
   await expect(page.getByText('所选银行账户账载余额',{exact:true})).toBeVisible()
   expect(await read(b,second)).toMatchObject({statement_id:id(second),book_balance:200})
 }finally{await f.api.dispose()}
})
test('合成原期初300未分户，网页明确给两户100/200、同原凭证不重复入账',async({page})=>{
 const f=await fixture('期初分户')
 try{
   await f.post('/api/opening-balances',{date:'2026-01-01',cash_balance:'0',bank_balance:'300.00',accounts_receivable:'0',
      inventory_value:'0',fixed_assets_original:'0',accumulated_depreciation:'0',intangible_assets_original:'0',accumulated_amortization:'0',
      accounts_payable:'0',tax_payable:'0',long_term_borrowings:'0',paid_in_capital:'300.00',retained_earnings:'0',force:false,bank_items:[]})
   const prior=(await f.get('/api/opening-balances'))[0]
   expect(prior.bank_allocation_status).toBe('pending')
   const a=await f.bank('实际甲户'),b=await f.bank('实际乙户')
   const before=(await f.get('/api/opening-balances'))[0];expect(before.can_bind).toBe(true)
   const entriesBefore=await f.get('/api/finance/journal/moves',{page:1,page_size:1000})
   await page.goto('/financial-reports?tab=opening-balance');await select(page,f.book)
   const button=page.getByTestId('opening-bind-banks').first();await expect(button).toBeEnabled();await button.click()
   const dialog=page.getByRole('dialog',{name:'明确期初银行分户（不重复入账）'})
   await expect(dialog).toBeVisible()
   await expect(dialog.getByTestId('opening-bind-confirm')).toBeDisabled()
   for(const [label,amount,index] of [['实际甲户','100',0],['实际乙户','200',1]]){
      await dialog.getByRole('button',{name:'添加银行分配',exact:true}).click()
      await pick(page,dialog.getByTestId('opening-bank-account-select').nth(index),new RegExp(label))
      const box=dialog.getByTestId('opening-bank-allocation-amount').nth(index).getByRole('spinbutton')
      await box.fill(amount);await box.press('Tab')
   }
   const confirm=dialog.getByTestId('opening-bind-confirm');await expect(confirm).toBeEnabled();await confirm.click()
   // Explicit secondary confirmation of these exact allocation facts.
   const wire=page.waitForResponse(r=>new URL(r.url()).pathname==='/api/opening-balances/'+prior.id+'/bind-banks'&&r.request().method()==='POST')
   await page.getByRole('button',{name:'确认分户',exact:true}).click()
   const actual=await wire;expect(actual.ok(),await actual.text()).toBe(true)
   const current=(await f.get('/api/opening-balances'))[0]
   expect(current).toMatchObject({id:prior.id,journal_move_id:prior.journal_move_id,bank_allocation_status:'allocated',can_bind:false})
   expect(current.bank_items.map(x=>[x.bank_account_id,Number(x.amount)]).sort((x,y)=>x[0]-y[0])).toEqual([[id(a),100],[id(b),200]])
   expect((await f.get('/api/finance/journal/moves',{page:1,page_size:1000})).total).toBe(entriesBefore.total)
   await expect(page.getByTestId('opening-bind-banks')).toHaveCount(0)
 }finally{await f.api.dispose()}
})
test('真实网页停用仍能读取，本次旧revision写拒绝，明确重新启用后新revision可写',async({page})=>{
 const f=await fixture('生命周期')
 try{
  await page.goto('/bank-accounts');await select(page,f.book)
  const writes=[];page.on('request',r=>{if(r.method()==='POST'&&new URL(r.url()).pathname.endsWith('/lifecycle'))writes.push(r.headers()['x-ledger-revision'])})
  const manage=page.getByTestId('ledger-lifecycle-manage')
  await manage.click()
  await page.getByTestId('ledger-lifecycle-state').getByText('停用',{exact:true}).click()
  await page.getByPlaceholder('填写实际原因').fill('合成测试明确暂停')
  await page.getByTestId('ledger-lifecycle-submit').click()
  await expect(page.getByTestId('ledger-readonly-banner')).toContainText('已停用')
  const choices=await data(await f.api.get('/api/accounts'))
  const disabled=choices.find(row=>row.id===f.book.id)
  expect(disabled.lifecycle_state).toBe('disabled');expect(disabled.lifecycle_revision).toBe(f.book.lifecycle_revision+1)
  const disabledHeaders={...f.headers,'X-Ledger-Revision':String(disabled.lifecycle_revision)}
  expect((await f.api.get('/api/bank-accounts',{headers:disabledHeaders})).ok()).toBe(true)
  const old=await f.api.post('/api/bank-accounts',{headers:f.headers,data:{bank_name:'旧表单不得写',account_number:'TEST-OLD',balance:'0'}})
  expect(old.status()).toBe(409)
  const readOnly=await f.api.post('/api/bank-accounts',{headers:disabledHeaders,data:{bank_name:'停用不得写',account_number:'TEST-OFF',balance:'0'}})
  expect(readOnly.status()).toBe(409)
  await manage.click()
  await page.getByTestId('ledger-lifecycle-state').getByText('启用',{exact:true}).click()
  await page.getByPlaceholder('填写实际原因').fill('合成测试正式恢复')
  await expect(page.getByTestId('ledger-lifecycle-submit')).toBeDisabled()
  await page.getByTestId('ledger-lifecycle-reenable').click()
  await page.getByTestId('ledger-lifecycle-submit').click()
  await expect(page.getByTestId('ledger-readonly-banner')).toHaveCount(0)
  const active=(await data(await f.api.get('/api/accounts'))).find(row=>row.id===f.book.id)
  expect(active.lifecycle_revision).toBe(disabled.lifecycle_revision+1)
  const oldAfter=await f.api.post('/api/bank-accounts',{headers:f.headers,data:{bank_name:'复启仍旧表单',account_number:'TEST-OLD2',balance:'0'}})
  expect(oldAfter.status()).toBe(409)
  const currentHeaders={...f.headers,'X-Ledger-Revision':String(active.lifecycle_revision)}
  await data(await f.api.post('/api/bank-accounts',{headers:currentHeaders,data:{bank_name:'复启明确新操作',account_number:'TEST-NEW',balance:'0'}}))
  const actual=await data(await f.api.get('/api/bank-accounts',{headers:currentHeaders}))
  expect(actual.items.map(row=>row.bank_name)).toEqual(['复启明确新操作'])
  expect(writes).toEqual([String(f.book.lifecycle_revision),String(disabled.lifecycle_revision)])
 }finally{await f.api.dispose()}
})
