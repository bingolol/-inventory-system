import { describe, it, expect, vi, beforeEach } from 'vitest'
import {fixtureLedger} from './ledgerScopeFixture'
import {useAccountStore} from '../../src/stores/account'
import {ElMessageBox} from 'element-plus'
import { mount,flushPromises } from '@vue/test-utils'
import commonApi from '../../src/api/common'
vi.mock('../../src/api/common',()=>({default:{getEnums:vi.fn()}}))

const api = vi.hoisted(() => ({
  getInvoices: vi.fn(),
  getInvoice: vi.fn(),
  quickCreateInvoice: vi.fn(),
  reverseInvoice: vi.fn(),
  updateInvoice: vi.fn(),
}))
vi.mock('../../src/api/invoices', () => ({ default: api }))

import RedInvoiceDialog from '../../src/components/invoices/RedInvoiceDialog.vue'

const invoiceDomains=()=>({invoice_direction:['in','out'],invoice_review_status:['not_required','pending','confirmed']})
beforeEach(() => {
  vi.clearAllMocks();localStorage.clear();api.getInvoices.mockResolvedValue({items:[],total:0})
  commonApi.getEnums.mockResolvedValue({values:invoiceDomains(),labels:{}})
})

async function createWrapper() {
  const {pinia}=fixtureLedger()
  const w=mount(RedInvoiceDialog, {
    props: { modelValue: true, invoice: null },
    global: {
      plugins:[pinia],
      stubs: {
        'el-dialog': { template: '<div><slot /><slot name="footer" /></div>', props: ['modelValue'] },
        'el-form': true,
        'el-form-item': true,
        'el-select': { template: '<select><slot /></select>' },
        'el-option': true,
        'el-input': { template: '<input />' },
        'el-date-picker': true,
        'el-alert': { template: '<div><slot /></div>' },
        'el-table': true,
        'el-table-column': true,
        'el-checkbox': true,
        'el-button': { template: '<button><slot /></button>' },
        'el-input-number':true,FlowGuidance:true,
      },
    },
  })
  await flushPromises();return w
}

const detail = {
  id: 1,
  is_red_invoice:false,
  invoice_no: 'BLUE-1',
  direction: 'out',
  invoice_type: 'ordinary',
  counterparty_name: '客户甲',
  seller_name: '本账本',
  buyer_name: '客户甲',
  red_applied_with_tax: 0,
  remaining_with_tax: 339,
  red_pending_count: 0,
  items: [
    {
      id: 11, product_id: 7, product_name: '同商品A', quantity: 3,
      unit_price: 100, tax_rate: 0.13, total_price: 300, tax_amount: 39,
      amount_with_tax: 339, remaining_quantity: 1,
      remaining_without_tax: 100, remaining_tax: 13, remaining_with_tax: 113,
    },
    {
      id: 12, product_id: 7, product_name: '同商品A', quantity: 2,
      unit_price: 100, tax_rate: 0.13, total_price: 200, tax_amount: 26,
      amount_with_tax: 226, remaining_quantity: 2,
      remaining_without_tax: 200, remaining_tax: 26, remaining_with_tax: 226,
    },
  ],
}

describe('RedInvoiceDialog', () => {
  it('同商品多行展示为独立原行，红冲行使用具体原行ID', async () => {
    api.getInvoice.mockResolvedValue(detail)
    const wrapper=await createWrapper()
    wrapper.vm.form.original_invoice_id=1
    await wrapper.vm.loadOriginal(1)
    expect(wrapper.vm.lineRows).toHaveLength(2)
    expect(wrapper.vm.lineRows.map(row => row.original_invoice_item_id)).toEqual([11, 12])
    expect(wrapper.vm.lineRows[0].product_name).toBe('同商品A')

    wrapper.vm.form.original_invoice_id = 1
    wrapper.vm.form.invoice_no = 'RED-1'
    wrapper.vm.form.issue_date = '2026-06-20'
    wrapper.vm.form.change_date = '2026-06-20'
    wrapper.vm.form.change_type = 'return'
    wrapper.vm.form.reason='实际合成原票依据'
    wrapper.vm.lineRows[0].selected = true
    wrapper.vm.applyTypeDefaults()
    const payload = wrapper.vm.buildPayload()
    expect(payload.items).toHaveLength(1)
    expect(payload.items[0].original_invoice_item_id).toBe(11)
    expect(payload.items[0].quantity).toBe(1)
    expect(payload.items[0].amount_without_tax).toBe('-100.00')
    expect(payload.items[0].amount_with_tax).toBe('-113.00')
  })

  it('折让行数量为 0，采购折让净额提示待处理', async () => {
    api.getInvoice.mockResolvedValue({ ...detail, direction: 'in' })
    const wrapper=await createWrapper()
    wrapper.vm.form.original_invoice_id=1
    await wrapper.vm.loadOriginal(1)
    wrapper.vm.form.change_type = 'allowance'
    wrapper.vm.lineRows[0].selected = true
    wrapper.vm.applyTypeDefaults()
    expect(wrapper.vm.lineRows[0].quantity).toBe(0)
    expect(wrapper.vm.lineWarning).toContain('采购折让')
    expect(wrapper.vm.lineWarning).toContain('不会自动入账')
  })

  it('保存时把票面税额和原行ID一起提交', async () => {
    api.getInvoice.mockResolvedValue(detail)
    const red={id:99,is_red_invoice:true,related_original_invoice_id:1,direction:'out',invoice_no:'RED-2',issue_date:'2026-06-20',booked_date:null,review_status:'confirmed',items:[]}
    api.quickCreateInvoice.mockResolvedValue({entity_type:'invoice',entity_id:99,data:red})
    api.getInvoice.mockImplementation(id=>Promise.resolve(id===99?red:detail))
    const wrapper=await createWrapper()
    wrapper.vm.form.original_invoice_id=1
    await wrapper.vm.loadOriginal(1)
    wrapper.vm.form.original_invoice_id = 1
    wrapper.vm.form.invoice_no = 'RED-2'
    wrapper.vm.form.change_type='return';wrapper.vm.form.reason='实际红票依据'
    wrapper.vm.form.issue_date = '2026-06-20'
    wrapper.vm.form.change_date = '2026-06-20'
    wrapper.vm.lineRows[0].selected = true
    wrapper.vm.applyTypeDefaults()
    const confirm=vi.spyOn(ElMessageBox,'confirm').mockResolvedValue('confirm')
    try{await wrapper.vm.save()}finally{confirm.mockRestore()}
    expect(api.quickCreateInvoice).toHaveBeenCalled()
    const payload = api.quickCreateInvoice.mock.calls[0][0]
    expect(payload.is_red_invoice).toBe(true)
    expect(payload.related_original_invoice_id).toBe(1)
    expect(payload.items[0].original_invoice_item_id).toBe(11)
    expect(payload.items[0].tax_amount).toBe('-13.00')
    expect(api.reverseInvoice).not.toHaveBeenCalled()
    expect(wrapper.vm.registered.id).toBe(99)
    wrapper.vm.reverseReason='核实实际冲红依据'
    const confirmReverse=vi.spyOn(ElMessageBox,'confirm').mockResolvedValue('confirm')
    try{api.reverseInvoice.mockResolvedValue({data:{red_invoice_id:99,original_invoice_id:1}});api.getInvoice.mockImplementation(id=>Promise.resolve(id===99?{...red,booked_date:'2026-06-20'}:detail));await wrapper.vm.reverseRegistered()}finally{confirmReverse.mockRestore()}
    expect(api.reverseInvoice).toHaveBeenCalledWith(1,99,'核实实际冲红依据',expect.objectContaining({_boundLedgerGrant:'workspace_admin'}))
  })
})


describe('已认证进项红票的独立人工复核', () => {
  const blue = {...detail, direction:'in', invoice_type:'special', certification_status:'certified'}
  const red = {id:99,is_red_invoice:true,related_original_invoice_id:1,direction:'in',
    invoice_no:'RED-REVIEW',issue_date:'2026-06-20',booked_date:null,review_status:'pending',
    review_reason:'原进项发票已认证/抵扣，红冲前需核对税务状态',
    items:[{product_id:7,original_invoice_item_id:11,quantity:1,amount_with_tax:'-113.00'}]}
  async function resumeReview() {
    api.getInvoice.mockImplementation(id=>Promise.resolve(id===99?red:blue))
    const wrapper=await createWrapper()
    wrapper.vm.resumeId=99
    await wrapper.vm.resume()
    return wrapper
  }
  it('先另确认真实依据，提交只含复核字段，重新读取原票，不自动冲红', async () => {
    const wrapper=await resumeReview()
    expect(wrapper.vm.canReview).toBe(false)
    wrapper.vm.reviewBasis='   '
    await wrapper.vm.reviewRegistered()
    expect(api.updateInvoice).not.toHaveBeenCalled()
    wrapper.vm.reviewBasis='实际原件核对依据'
    expect(wrapper.vm.canReview).toBe(true)
    const confirm=vi.spyOn(ElMessageBox,'confirm').mockResolvedValue('confirm')
    api.updateInvoice.mockImplementation(async()=>{
      api.getInvoice.mockImplementation(id=>Promise.resolve(id===99?{...red,review_status:'confirmed',review_reason:'实际原件核对依据'}:blue))
      return {entity_id:99}
    })
    try{await wrapper.vm.reviewRegistered()}finally{confirm.mockRestore()}
    expect(api.updateInvoice).toHaveBeenCalledTimes(1)
    expect(api.updateInvoice.mock.calls[0].slice(0,2)).toEqual([99,{review_status:'confirmed',review_reason:'实际原件核对依据'}])
    expect(api.getInvoice).toHaveBeenCalledWith(99,expect.any(Object))
    expect(api.getInvoice).toHaveBeenCalledWith(1,expect.any(Object))
    expect(wrapper.vm.registered.review_status).toBe('confirmed')
    expect(wrapper.vm.registered.booked_date).toBe(null)
    expect(wrapper.vm.reviewBasis).toBe('')
    expect(api.reverseInvoice).not.toHaveBeenCalled()
    wrapper.unmount()
  })
  it('取消及实际仍待核的返回不会冒称已复核或冲红', async () => {
    const wrapper=await resumeReview()
    wrapper.vm.reviewBasis='实际原件核对依据'
    let confirm=vi.spyOn(ElMessageBox,'confirm').mockRejectedValue('cancel')
    try{await wrapper.vm.reviewRegistered()}finally{confirm.mockRestore()}
    expect(api.updateInvoice).not.toHaveBeenCalled()
    confirm=vi.spyOn(ElMessageBox,'confirm').mockResolvedValue('confirm')
    api.updateInvoice.mockResolvedValue({entity_id:99})
    try{await wrapper.vm.reviewRegistered()}finally{confirm.mockRestore()}
    expect(api.updateInvoice).toHaveBeenCalledTimes(1)
    expect(wrapper.vm.registered.review_status).toBe('pending')
    expect(wrapper.vm.canReverse).toBe(false)
    expect(wrapper.vm.pendingMessage).toContain('实际复核尚未通过')
    expect(api.reverseInvoice).not.toHaveBeenCalled()
    wrapper.unmount()
  })
  it('缺原始关联行不能发人工确认请求', async () => {
    const wrapper=await resumeReview()
    wrapper.vm.registered={...red,items:[{product_id:7,original_invoice_item_id:999}]}
    wrapper.vm.reviewBasis='实际原件核对依据'
    expect(wrapper.vm.canReview).toBe(false)
    await wrapper.vm.reviewRegistered()
    expect(api.updateInvoice).not.toHaveBeenCalled()
    wrapper.unmount()
  })
})


describe('已登记红票只凭本次实际回读的原件办理',()=>{
  const blue={...detail,invoice_no:'BLUE-1'}
  const red={id:99,is_red_invoice:true,related_original_invoice_id:1,direction:'out',
    invoice_no:'RED-READBACK',issue_date:'2026-06-20',change_date:'2026-06-20',
    amount_with_tax:'-113.00',booked_date:null,review_status:'confirmed',
    items:[{product_id:7,original_invoice_item_id:11,quantity:1,amount_with_tax:'-113.00'}]}
  const actual=()=>api.getInvoice.mockImplementation(id=>Promise.resolve(id===99?red:blue))

  it.each(['red-id','blue-id','network','changed-original'])('刷新%s失败不沿用上次原红蓝票行动，实际重读才能恢复',async failure=>{
    actual()
    const wrapper=await createWrapper()
    try{
      wrapper.vm.resumeId=99
      await wrapper.vm.resume()
      wrapper.vm.reverseReason='真实冲红依据'
      expect(wrapper.vm.registered.id).toBe(99)
      expect(wrapper.vm.originalInvoice.id).toBe(1)
      expect(wrapper.vm.canReverse).toBe(true)
      api.getInvoice.mockImplementation(id=>{
        if(failure==='network')return Promise.reject(Error('合成读取失败'))
        if(failure==='red-id'&&id===99)return Promise.resolve({...red,id:98})
        if(failure==='changed-original'&&id===99)return Promise.resolve({...red,related_original_invoice_id:2})
        if(failure==='blue-id'&&id===1)return Promise.resolve({...blue,id:2})
        return Promise.resolve(id===99?red:blue)
      })
      await wrapper.vm.refreshRegistered()
      expect(wrapper.vm.registered).toBe(null)
      expect(wrapper.vm.originalInvoice).toBe(null)
      expect(wrapper.vm.pendingMessage).toContain('待核')
      expect(wrapper.vm.resumeId).toBe(99)
      expect(wrapper.vm.canReverse).toBe(false)
      expect(wrapper.vm.canReview).toBe(false)
      expect(wrapper.vm.canRegister).toBe(false)
      await wrapper.vm.reverseRegistered()
      await wrapper.vm.reviewRegistered()
      await wrapper.vm.save()
      expect(api.reverseInvoice).not.toHaveBeenCalled()
      expect(api.updateInvoice).not.toHaveBeenCalled()
      expect(api.quickCreateInvoice).not.toHaveBeenCalled()
      if(failure==='changed-original'){
        // Even an internally matching wrong pair must not replace a known original on retry.
        api.getInvoice.mockImplementation(id=>Promise.resolve(id===99?{...red,related_original_invoice_id:2}:{...blue,id:2}))
        await wrapper.vm.resume()
        expect(wrapper.vm.registered).toBe(null)
        expect(wrapper.vm.canReverse).toBe(false)
      }
      actual()
      await wrapper.vm.resume()
      expect(wrapper.vm.registered.id).toBe(99)
      expect(wrapper.vm.originalInvoice.id).toBe(1)
      expect(wrapper.vm.registered.amount_with_tax).toBe('-113.00')
      expect(wrapper.vm.reverseReason).toBe('')
      wrapper.vm.reverseReason='重新核对真实原件'
      expect(wrapper.vm.canReverse).toBe(true)
      expect(api.reverseInvoice).not.toHaveBeenCalled()
    }finally{wrapper.unmount()}
  })

  it('已认证原票的复核读取失败，旧待核记录不得继续送审',async()=>{
    const pending={...red,direction:'in',review_status:'pending',review_reason:'必须核对认证状态'}
    const certified={...blue,direction:'in',certification_status:'certified'}
    api.getInvoice.mockImplementation(id=>Promise.resolve(id===99?pending:certified))
    const wrapper=await createWrapper()
    try{
      wrapper.vm.resumeId=99
      await wrapper.vm.resume()
      wrapper.vm.reviewBasis='真实复核依据'
      expect(wrapper.vm.canReview).toBe(true)
      api.getInvoice.mockRejectedValue(Error('合成原件目前不可读'))
      await wrapper.vm.refreshRegistered()
      expect(wrapper.vm.registered).toBe(null)
      expect(wrapper.vm.canReview).toBe(false)
      expect(wrapper.vm.canReverse).toBe(false)
      await wrapper.vm.reviewRegistered()
      expect(api.updateInvoice).not.toHaveBeenCalled()
      expect(api.reverseInvoice).not.toHaveBeenCalled()
    }finally{wrapper.unmount()}
  })

  it('一次正式登记回执指错原蓝票，不开启冲红；该错误ID重读也不能冒充本次原件',async()=>{
    actual()
    const wrong={...red,related_original_invoice_id:2}
    api.getInvoice.mockImplementation(id=>Promise.resolve(id===99?wrong:id===2?{...blue,id:2}:blue))
    api.quickCreateInvoice.mockResolvedValue({entity_type:'invoice',entity_id:99})
    const wrapper=await createWrapper()
    const confirm=vi.spyOn(ElMessageBox,'confirm').mockResolvedValue('confirm')
    try{
      wrapper.vm.form.original_invoice_id=1
      await wrapper.vm.loadOriginal(1)
      Object.assign(wrapper.vm.form,{invoice_no:red.invoice_no,issue_date:red.issue_date,change_date:red.change_date,
        change_type:'return',reason:'合成实际原票依据'})
      wrapper.vm.lineRows[0].selected=true
      wrapper.vm.applyTypeDefaults()
      await wrapper.vm.save()
      expect(api.quickCreateInvoice).toHaveBeenCalledTimes(1)
      expect(api.quickCreateInvoice.mock.calls[0][0].related_original_invoice_id).toBe(1)
      expect(wrapper.vm.registered).toBe(null)
      expect(wrapper.vm.canReverse).toBe(false)
      expect(wrapper.vm.canRegister).toBe(false)
      expect(api.getInvoice.mock.calls.some(([id])=>id===2)).toBe(false)
      await wrapper.vm.resume()
      expect(wrapper.vm.registered).toBe(null)
      await wrapper.vm.save()
      await wrapper.vm.reverseRegistered()
      expect(api.quickCreateInvoice).toHaveBeenCalledTimes(1)
      expect(api.reverseInvoice).not.toHaveBeenCalled()
      expect(api.updateInvoice).not.toHaveBeenCalled()
    }finally{confirm.mockRestore();wrapper.unmount()}
  })

  it('等待原蓝票期间切账，旧账读回不得重新开启冲红/复核',async()=>{
    let resolveBlue
    const pendingBlue=new Promise(resolve=>{resolveBlue=resolve})
    api.getInvoice.mockImplementation(id=>id===99?Promise.resolve(red):pendingBlue)
    const wrapper=await createWrapper()
    try{
      wrapper.vm.resumeId=99
      const reading=wrapper.vm.resume()
      await flushPromises()
      expect(api.getInvoice.mock.calls.map(([id])=>id)).toEqual([99,1])
      useAccountStore(wrapper.vm.$pinia).setCurrentAccount(22)
      resolveBlue(blue)
      await reading
      expect(wrapper.vm.registered).toBe(null)
      expect(wrapper.vm.originalInvoice).toBe(null)
      expect(wrapper.vm.canRegister).toBeFalsy()
      expect(wrapper.vm.canReverse).toBeFalsy()
      expect(wrapper.vm.canReview).toBeFalsy()
      await wrapper.vm.reverseRegistered()
      await wrapper.vm.reviewRegistered()
      expect(api.reverseInvoice).not.toHaveBeenCalled()
      expect(api.updateInvoice).not.toHaveBeenCalled()
      expect(api.quickCreateInvoice).not.toHaveBeenCalled()
    }finally{wrapper.unmount()}
  })
})

describe('exact wire identity and red eligibility before any mutation',()=>{
 it('missing list red flag is not a known blue option; real non-red row is allowed',async()=>{
   const valid={...detail,red_status:'partial',amount_with_tax:'565.00'}
   const missing={...valid};delete missing.is_red_invoice
   api.getInvoices.mockResolvedValue({items:[missing],total:1})
   const wrapper=await createWrapper()
   try{
     expect(wrapper.vm.originalOptions).toEqual([])
     api.getInvoices.mockResolvedValue({items:[valid],total:1})
     await wrapper.vm.loadOptions()
     expect(wrapper.vm.originalOptions.map(row=>row.id)).toEqual([1])
     expect(api.quickCreateInvoice).not.toHaveBeenCalled()
   }finally{wrapper.unmount()}
 })
 it.each(['missing-line-id','duplicate-line-id'])('%s must not create ambiguous original row selections',async(kind)=>{
   const first={...detail.items[0]}
   if(kind==='missing-line-id')delete first.id
   const rows=kind==='duplicate-line-id'?[first,{...detail.items[1],id:first.id}]:[first]
   api.getInvoice.mockResolvedValue({...detail,items:rows})
   const wrapper=await createWrapper()
   try{
     wrapper.vm.form.original_invoice_id=1;await wrapper.vm.loadOriginal(1)
     expect(wrapper.vm.originalInvoice).toBe(null)
     expect(wrapper.vm.lineRows).toEqual([])
     expect(wrapper.vm.canRegister).toBe(false)
     await wrapper.vm.save();expect(api.quickCreateInvoice).not.toHaveBeenCalled()
     api.getInvoice.mockResolvedValue(detail);await wrapper.vm.loadOriginal(1)
     expect(wrapper.vm.lineRows.map(row=>row.original_invoice_item_id)).toEqual([11,12])
   }finally{wrapper.unmount()}
 })
 it('missing registered review status must not unlock reversal, exact explicit approved read restores possibility',async()=>{
   const red={id:99,is_red_invoice:true,invoice_no:'RED-EXACT',direction:'out',
    related_original_invoice_id:1,booked_date:null,review_status:'confirmed',items:[]}
   const missing={...red};delete missing.review_status
   api.getInvoice.mockImplementation(id=>Promise.resolve(id===99?missing:detail))
   const wrapper=await createWrapper()
   try{
     wrapper.vm.resumeId=99;await wrapper.vm.resume()
     wrapper.vm.reverseReason='真实原件依据'
     expect(wrapper.vm.registered).toBe(null)
     expect(wrapper.vm.canReverse).toBe(false)
     await wrapper.vm.reverseRegistered()
     expect(api.reverseInvoice).not.toHaveBeenCalled()
     api.getInvoice.mockImplementation(id=>Promise.resolve(id===99?red:detail))
     await wrapper.vm.resume();wrapper.vm.reverseReason='重新核对实际原件'
     expect(wrapper.vm.registered.id).toBe(99)
     expect(wrapper.vm.canReverse).toBe(true)
     expect(api.reverseInvoice).not.toHaveBeenCalled()
   }finally{wrapper.unmount()}
 })
})

describe('实际后端发票枚举是读侧必要来源',()=>{
 it.each(['invoice_direction','invoice_review_status'])('缺少%s不可登记，重新取得真实词汇后正常加载原蓝票',async domain=>{
   const missing=invoiceDomains();delete missing[domain]
   commonApi.getEnums.mockResolvedValue({values:missing,labels:{}})
   api.getInvoice.mockResolvedValue(detail)
   const wrapper=await createWrapper()
   try{
     wrapper.vm.form.original_invoice_id=1
     await wrapper.vm.loadOriginal(1)
     expect(wrapper.vm.originalInvoice).toBeNull()
     expect(wrapper.vm.canRegister).toBe(false)
     expect(api.getInvoice).not.toHaveBeenCalled()
     await wrapper.vm.save()
     expect(api.quickCreateInvoice).not.toHaveBeenCalled()
     commonApi.getEnums.mockResolvedValue({values:invoiceDomains(),labels:{}})
     await wrapper.vm.loadOriginal(1)
     expect(wrapper.vm.originalInvoice.id).toBe(1)
     expect(wrapper.vm.lineRows.map(row=>row.original_invoice_item_id)).toEqual([11,12])
   }finally{wrapper.unmount()}
 })
 it.each([
   ['已下发正常销向','out','confirmed',invoiceDomains(),true],
   ['历史明确null','out',null,invoiceDomains(),true],
   ['待复核','out','pending',invoiceDomains(),false],
   ['缺复核字段','out',undefined,invoiceDomains(),false],
   ['未下发销向','out','confirmed',{...invoiceDomains(),invoice_direction:['in']},false],
   ['未来未知方向','other','confirmed',{...invoiceDomains(),invoice_direction:['in','out','other']},false],
   ['未下发确认','out','confirmed',{...invoiceDomains(),invoice_review_status:['not_required','pending']},false],
   ['未来已识别但未完成复核','out','on_hold',{...invoiceDomains(),invoice_review_status:['not_required','pending','confirmed','on_hold']},false],
 ])('%s不能把未知或尚未完成的业务事实作为冲红权利',async(_label,direction,status,values,allowed)=>{
   commonApi.getEnums.mockResolvedValue({values,labels:{}})
   const red={id:99,is_red_invoice:true,invoice_no:'RED-ENUM',direction,
     related_original_invoice_id:1,booked_date:null,review_status:status,items:[]}
   api.getInvoice.mockImplementation(id=>Promise.resolve(id===99?red:{...detail,direction}))
   const wrapper=await createWrapper()
   try{
     wrapper.vm.resumeId=99;await wrapper.vm.resume()
     wrapper.vm.reverseReason='真实冲红依据'
     expect(Boolean(wrapper.vm.canReverse)).toBe(allowed)
     expect(api.reverseInvoice).not.toHaveBeenCalled()
     expect(api.quickCreateInvoice).not.toHaveBeenCalled()
     if(!allowed){await wrapper.vm.reverseRegistered();expect(api.reverseInvoice).not.toHaveBeenCalled()}
   }finally{wrapper.unmount()}
 })
})
