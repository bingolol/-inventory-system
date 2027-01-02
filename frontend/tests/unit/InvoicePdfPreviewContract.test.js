import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import ElementPlus from 'element-plus'
import Invoices from '../../src/views/Invoices.vue'
import { useAccountStore } from '../../src/stores/account'
import { createLedgerPinia, testBinding } from '../support/ledger-pinia'

// Keep the actual API modules, page, and ledger-bound Blob decoder, but give
// the Axios transport a known boundary response; real HTTP is tested in the
// backend attachment authority integration tests.
vi.mock('../../src/api/index',()=>({
  default:{get:vi.fn(),post:vi.fn(),put:vi.fn(),patch:vi.fn(),delete:vi.fn()},
  handleError:vi.fn(),
}))
import api from '../../src/api/index'
import uploadApi from '../../src/api/upload'

const INVOICE_ID=17
const PDF_PATH='/invoices/'+INVOICE_ID+'/pdf'
const pdf=()=>({data:new Blob(['%PDF-synthetic'],{type:'application/pdf'})})
let wrapper,created,revoke,pdfResponse

beforeEach(()=>{
  vi.clearAllMocks()
  created=vi.spyOn(URL,'createObjectURL').mockReturnValue('blob:synthetic-pdf')
  revoke=vi.spyOn(URL,'revokeObjectURL').mockImplementation(()=>{})
  pdfResponse=()=>Promise.resolve(pdf())
  api.get.mockImplementation((path)=>{
    if(path===PDF_PATH)return pdfResponse()
    if(path==='/invoices')return Promise.resolve({items:[],total:0,summary:{}})
    if(path==='/tax-report')return Promise.resolve({output_tax_l1:0,input_tax_l1:0,tax_payable:0})
    if(path==='/enums')return Promise.resolve({values:{},labels:{}})
    throw Error('Unexpected preview request '+path)
  })
})
afterEach(()=>{
  wrapper?.unmount();wrapper=null
  created.mockRestore();revoke.mockRestore()
})

async function mountInvoices(){
  const pinia=createLedgerPinia()
  const router=createRouter({history:createMemoryHistory(),routes:[{path:'/invoices',component:Invoices}]})
  await router.push('/invoices');await router.isReady()
  wrapper=mount(Invoices,{
    global:{plugins:[pinia,ElementPlus,router],stubs:{InvoiceFormDialog:true,RedInvoiceDialog:true,ImageUpload:true}}
  })
  await flushPromises()
  return useAccountStore(pinia)
}

it('actual image API requests only the opaque ID and binary transport in the original ledger scope',async()=>{
  const body={data:new Blob(['synthetic'],{type:'image/png'})}
  api.get.mockResolvedValueOnce(body)
  const id='opaque-image-id'
  expect(await uploadApi.fetchImage(id,testBinding)).toBe(body)
  expect(api.get).toHaveBeenCalledWith('/attachments/images/'+id,{...testBinding,responseType:'blob'})
})

it.each([
  ['image instead of PDF',()=>({data:new Blob(['synthetic'],{type:'image/png'})})],
  ['HTML instead of PDF',()=>({data:new Blob(['<html>synthetic</html>'],{type:'text/html'})})],
  ['empty PDF',()=>({data:new Blob([],{type:'application/pdf'})})],
  ['JSON instead of Blob',()=>({data:{message:'not the invoice'}})],
])('actual invoice preview rejects %s before creating an object URL',async(_name,invalid)=>{
  await mountInvoices()
  pdfResponse=()=>Promise.resolve(invalid())
  await wrapper.vm.$.setupState.previewPdf(INVOICE_ID);await flushPromises()
  expect(api.get).toHaveBeenCalledWith(PDF_PATH,{...testBinding,responseType:'blob'})
  expect(created).not.toHaveBeenCalled()
  expect(wrapper.vm.$.setupState.pdfBlob.status.value).toBe('error')
  expect(wrapper.vm.$.setupState.pdfBlob.url.value).toBe('')
  pdfResponse=()=>Promise.resolve(pdf())
  await wrapper.vm.$.setupState.loadPdf();await flushPromises()
  expect(created).toHaveBeenCalledTimes(1)
  expect(created.mock.calls[0][0].type).toBe('application/pdf')
  expect(wrapper.vm.$.setupState.pdfBlob.url.value).toBe('blob:synthetic-pdf')
})

it('actual invoice preview revokes the authorized URL and discards a late response on ledger switch',async()=>{
  const store=await mountInvoices()
  await wrapper.vm.$.setupState.previewPdf(INVOICE_ID);await flushPromises()
  expect(created).toHaveBeenCalledTimes(1)
  expect(wrapper.vm.$.setupState.pdfBlob.url.value).toBe('blob:synthetic-pdf')
  let finish
  pdfResponse=()=>new Promise(resolve=>{finish=resolve})
  const pending=wrapper.vm.$.setupState.loadPdf()
  expect(typeof finish).toBe('function')
  store.setCurrentAccount('2')
  finish(pdf());await pending;await flushPromises()
  expect(revoke).toHaveBeenCalledWith('blob:synthetic-pdf')
  expect(created).toHaveBeenCalledTimes(1)
  expect(wrapper.vm.$.setupState.pdfBlob.url.value).toBe('')
  expect(wrapper.vm.$.setupState.pdfVisible).toBe(false)
  expect(api.get.mock.calls.filter(([path])=>path===PDF_PATH)).toHaveLength(2)
})

const invoiceDetail=id=>({id,invoice_no:'INVOICE-'+id,direction:'out',invoice_type:'ordinary',
  issue_date:'2026-06-10T00:00:00',counterparty_name:'实际合成客户',certification_status:'uncertified',
  notes:'',pdf_path:null,tax_rate:'0.13',amount_without_tax:'100.00',tax_amount:'13.00',
  amount_with_tax:'113.00',is_red_invoice:false,can_edit:true,red_applied_with_tax:'0.00',
  remaining_with_tax:'113.00',red_pending_count:0,items:[{id:id+100,product_id:2,
    product_name:'实际合成商品',quantity:1,total_price:'100.00',tax_amount:'13.00',
    amount_with_tax:'113.00',red_applied_with_tax:'0.00',remaining_with_tax:'113.00'}]})

describe('current invoice reads preserve exact current original and facts',()=>{
 it.each(['edit','original'])('same ledger two %s reads: late A must not replace selected B',async(kind)=>{
   await mountInvoices()
   const vm=wrapper.vm.$.setupState
   let finish
   api.get.mockImplementation(path=>path==='/invoices/17'?new Promise(resolve=>{finish=resolve}):
     path==='/invoices/18'?Promise.resolve(invoiceDetail(18)):Promise.reject(Error('unexpected read')))
   const open=id=>kind==='edit'?vm.openEditDialog({id,can_edit:true}):vm.openOriginal(id)
   const a=open(17)
   await open(18);await flushPromises()
   expect(kind==='edit'?vm.editingInvoice.id:vm.originalInvoice.id).toBe(18)
   finish(invoiceDetail(17));await a;await flushPromises()
   expect(kind==='edit'?vm.editingInvoice.id:vm.originalInvoice.id).toBe(18)
   expect(api.get).toHaveBeenCalledWith('/invoices/18',expect.objectContaining({_boundLedgerUid:testBinding._boundLedgerUid}))
   expect(api.put).not.toHaveBeenCalled()
 })
 it.each(['edit','original'])('%s missing actual source or money cannot open old facts; correct explicit zero/null are different',async(kind)=>{
   await mountInvoices()
   const vm=wrapper.vm.$.setupState
   const row=invoiceDetail(17)
   const invalid={...row}
   delete invalid[kind==='edit'?'amount_without_tax':'remaining_with_tax']
   api.get.mockResolvedValueOnce(invalid)
   const open=()=>kind==='edit'?vm.openEditDialog({id:17,can_edit:true}):vm.openOriginal(17)
   await open();await flushPromises()
   expect(kind==='edit'?vm.dialogVisible:vm.originalVisible).toBe(false)
   expect(kind==='edit'?vm.editingInvoice:vm.originalInvoice).toBe(null)
   api.get.mockResolvedValueOnce({...row,amount_without_tax:'0.00',remaining_with_tax:null})
   await open();await flushPromises()
   expect(kind==='edit'?vm.dialogVisible:vm.originalVisible).toBe(true)
   expect(kind==='edit'?vm.editingInvoice.amount_without_tax:vm.originalInvoice.remaining_with_tax).toBe(kind==='edit'?'0.00':null)
   expect(api.put).not.toHaveBeenCalled()
 })
 it.each(['edit','original'])('%s cross-ledger late response is not published',async(kind)=>{
   const store=await mountInvoices();const vm=wrapper.vm.$.setupState
   let finish
   api.get.mockImplementation(path=>path==='/invoices/17'?new Promise(resolve=>{finish=resolve}):Promise.reject(Error('unexpected read')))
   const a=kind==='edit'?vm.openEditDialog({id:17,can_edit:true}):vm.openOriginal(17)
   store.setCurrentAccount('2');finish(invoiceDetail(17));await a;await flushPromises()
   expect(kind==='edit'?vm.dialogVisible:vm.originalVisible).toBe(false)
   expect(kind==='edit'?vm.editingInvoice:vm.originalInvoice).toBe(null)
   expect(api.put).not.toHaveBeenCalled()
 })
})
