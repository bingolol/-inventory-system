import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import {createPinia,setActivePinia} from 'pinia'
import {useAccountStore} from '../../src/stores/account'
import {useAuthStore} from '../../src/stores/auth'
import {translateReportWarnings, importReportWarnings, previewReportExplanation, createReportExplanation} from '../../src/api/reportFill'
vi.mock('../../src/api/reportFill',()=>({
  translateReportWarnings:vi.fn(),importReportWarnings:vi.fn(),
  createReportExplanation:vi.fn(),decideReportWarning:vi.fn(),previewReportExplanation:vi.fn(),
}))
import ReportWarningWorkbench from '../../src/components/ReportWarningWorkbench.vue'

const warning = {
  id: 36,
  status: 'open',
  category: 'must_fix',
  row_code: 'IS-0',
  field_label: '联想Q7显示器',
  column_code: 'end_amount',
  unit: '元',
  period_start: '2026-01-01',
  period_end: '2026-12-31',
  source: 'internal_check',
  source_text: '缺少折旧流水：2026-07、2026-08；请审阅资产并通过正式计提入口处理',
  source_url: '',
  source_date: '',
  check_code: 'missing_depreciation',
  current_value: null,
  expected_value: null,
  decision: null,
  decision_revision: 0,
  suggested_category: 'must_fix',
  suggestion_reason: '系统建议',
  source_links: [],
}

const book={id:11,name:'合成甲账',ledger_uid:'a'.repeat(32),lifecycle_revision:1,lifecycle_state:'active',membership_generation:'workspace_admin'}
const other={...book,id:12,name:'合成乙账',ledger_uid:'b'.repeat(32)}
function signedPinia(){
  const pinia=createPinia();setActivePinia(pinia)
  const account=useAccountStore();account.bindInstance('fixture-instance');account.setAccounts([book,other]);account.setCurrentAccount(11)
  const auth=useAuthStore();auth.username='合成用户';auth.accessToken='isolated-unit';auth.expiresAt=Date.now()+3600000
  return pinia
}
beforeEach(()=>{localStorage.clear();vi.resetAllMocks()})

describe('警告工作台中文定位与下钻', () => {
  it('检查码显示中文，下钻参数带 warning_id', async () => {
    const wrapper = mount(ReportWarningWorkbench, {
      props: {
        warnings: [warning],
        report: { report_type: 'annual', period_start: '2026-01-01', period_end: '2026-12-31', rows: [] },
      },
      global: { plugins: [ElementPlus,signedPinia()] },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('折旧缺期')
    expect(wrapper.text()).not.toContain('missing_depreciation')

    const drill = wrapper.findAll('button').find(button => button.text() === '下钻')
    expect(drill).toBeTruthy()
    await drill.trigger('click')
    const payload = wrapper.emitted('open-trace')[0][0]
    expect(payload.warning_id).toBe(36)
    expect(payload.line).toBe('IS-0')
    wrapper.unmount()
  })
})


const reportA={report_type:'monthly',period_start:'2026-06-01',period_end:'2026-06-30',
  prepared_fingerprint:'synthetic-report-a',income_statement:[{line_no:1,name:'营业收入'}]}
const anchorA='monthly:2026-06-01:2026-06-30'
const reportB={...reportA,period_start:'2026-07-01',period_end:'2026-07-31',prepared_fingerprint:'synthetic-report-b'}
const anchorB='monthly:2026-07-01:2026-07-31'
const firstText='营业收入 100.00 99.00 不相等'
const secondText='营业收入 200.00 198.00 不相等'
function translated(text=firstText,amount='100.00',unit='元'){
  return {items:[{index:0,statement:'income_statement',statement_label:'利润表',line_no:1,
    row_code:'IS-1',column_code:'period_amount',field_label:'营业收入',current_value:amount,
    expected_value:'99.00',unit,page_values:{},source_text:text,category:'pending_confirm',
    suggested_category:'verify',suggestion_reason:'合成实际字段',matched:true}],unmatched:[],
    summary:{parsed:1,matched:1,unmatched:0,headers:0}}
}
const result={created:[17],duplicates:[],invalid:[],batch_id:'synthetic-warning-batch'}
function deferred(){let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b});return {promise,resolve,reject}}
function view(){
  const pinia=signedPinia()
  const w=mount(ReportWarningWorkbench,{props:{warnings:[],report:reportA,anchorKey:anchorA},
    global:{plugins:[pinia],stubs:{FlowGuidance:true,'el-dialog':{props:['modelValue'],
      template:'<div v-if="modelValue"><slot/><slot name="footer"/></div>'},
      'el-button':{props:['disabled'],template:'<button :disabled="disabled"><slot/></button>'},
      'el-form':true,'el-form-item':true,'el-select':true,'el-option':true,
      'el-date-picker':true,'el-input':true,'el-alert':true,'el-table':true,'el-table-column':true,'el-empty':true,
      'el-radio-group':true,'el-radio-button':true}}})
  w.vm.openImport();w.vm.importForm.raw_text=firstText
  return w
}
async function ready(w, payload=translated()){
  translateReportWarnings.mockResolvedValueOnce(payload)
  await w.vm.parseImport();await flushPromises()
  expect(w.vm.editItems).toHaveLength(1)
}
describe('警告解析与确认只使用同一原文、属期和来源快照',()=>{
  it.each([
    ['raw_text',secondText],['unit','万元'],['source','user_note'],
    ['source_url','https://example.invalid/other'],['source_date','2026-06-29'],
  ])('解析后改%s，不得用旧行和新证据确认',async(field,value)=>{
    const w=view()
    try{
      await ready(w)
      w.vm.importForm[field]=value;await flushPromises()
      importReportWarnings.mockResolvedValueOnce(result)
      await w.vm.confirmImport()
      expect(importReportWarnings).not.toHaveBeenCalled()
      expect(w.vm.editItems).toHaveLength(0)
      expect(w.vm.translated).toBeNull()
    }finally{w.unmount()}
  })
  it('解析后改变报告属期、anchor，旧解析不可确认',async()=>{
    const w=view()
    try{
      await ready(w);await w.setProps({report:reportB,anchorKey:anchorB})
      importReportWarnings.mockResolvedValueOnce(result)
      await w.vm.confirmImport()
      expect(importReportWarnings).not.toHaveBeenCalled()
      expect(w.vm.editItems).toHaveLength(0)
    }finally{w.unmount()}
  })
  it('同一输入重新解析时清旧结果，失败后不能确认',async()=>{
    const w=view(), pending=deferred()
    try{
      await ready(w)
      translateReportWarnings.mockReturnValueOnce(pending.promise)
      const second=w.vm.parseImport()
      expect(w.vm.editItems).toHaveLength(0)
      await w.vm.confirmImport();expect(importReportWarnings).not.toHaveBeenCalled()
      pending.reject(new Error('实际解析服务失败'));await second;await flushPromises()
      expect(w.vm.importError).toContain('实际解析服务失败')
      expect(w.vm.translated).toBeNull()
      await w.vm.confirmImport();expect(importReportWarnings).not.toHaveBeenCalled()
    }finally{w.unmount()}
  })
  it('旧解析迟到不得覆盖新输入；原同属期的新解析可确认',async()=>{
    const w=view(), pending=deferred()
    try{
      translateReportWarnings.mockReturnValueOnce(pending.promise)
      const old=w.vm.parseImport()
      w.vm.importForm.raw_text=secondText;await flushPromises()
      await ready(w,translated(secondText,'200.00'))
      pending.resolve(translated(firstText,'100.00'));await old;await flushPromises()
      expect(w.vm.editItems[0].source_text).toBe(secondText)
      expect(w.vm.editItems[0].current_value).toBe('200.00')
      importReportWarnings.mockResolvedValueOnce(result);await w.vm.confirmImport()
      expect(importReportWarnings).toHaveBeenCalledWith(expect.objectContaining({
        period_start:reportA.period_start,anchor_key:anchorA,
        items:[expect.objectContaining({source_text:secondText,current_value:'200.00'})],
      }),expect.objectContaining({_boundLedgerUid:book.ledger_uid}))
    }finally{w.unmount()}
  })
  it('关闭重开后旧原文的迟到响应不可作为新预览',async()=>{
    const w=view(), pending=deferred()
    try{
      translateReportWarnings.mockReturnValueOnce(pending.promise)
      const old=w.vm.parseImport();w.vm.importVisible=false
      w.vm.openImport();w.vm.importForm.raw_text=secondText
      await ready(w,translated(secondText,'200.00'))
      pending.resolve(translated(firstText));await old;await flushPromises()
      expect(w.vm.editItems[0].source_text).toBe(secondText)
    }finally{w.unmount()}
  })
  it('当前已核的原快照允许手工改行金额，同一来源和真实账套确认一次',async()=>{
    const w=view()
    try{
      w.vm.importForm.source_url='https://example.invalid/actual';w.vm.importForm.source_date='2026-06-30'
      await ready(w);w.vm.editItems[0].expected_value='98.00'
      expect(translateReportWarnings).toHaveBeenCalledWith(expect.objectContaining({raw_text:firstText,
        anchor_key:anchorA,source_url:'https://example.invalid/actual',source_date:'2026-06-30'}),
        expect.objectContaining({_boundLedgerUid:book.ledger_uid}))
      importReportWarnings.mockResolvedValueOnce(result)
      await w.vm.confirmImport();await flushPromises()
      expect(importReportWarnings).toHaveBeenCalledTimes(1)
      expect(importReportWarnings).toHaveBeenCalledWith(expect.objectContaining({
        anchor_key:anchorA,period_start:reportA.period_start,period_end:reportA.period_end,
        source_url:'https://example.invalid/actual',source_date:'2026-06-30',
        items:[expect.objectContaining({expected_value:'98.00',source_text:firstText,category:'pending_confirm'})],
      }),expect.objectContaining({_boundLedgerUid:book.ledger_uid,_boundAccountId:'11'}))
      expect(w.emitted('changed')).toHaveLength(1)
      expect(w.vm.importVisible).toBe(false)
    }finally{w.unmount()}
  })
  it('确认在途切换属期，不重复写旧数据也不关闭新属期对话',async()=>{
    const w=view(), pending=deferred()
    try{
      await ready(w);importReportWarnings.mockReturnValueOnce(pending.promise)
      const sending=w.vm.confirmImport()
      await w.setProps({report:reportB,anchorKey:anchorB})
      w.vm.importForm.raw_text=secondText
      await w.vm.confirmImport()
      expect(importReportWarnings).toHaveBeenCalledTimes(1)
      pending.resolve(result);await sending;await flushPromises()
      expect(w.vm.importVisible).toBe(true)
      expect(w.vm.editItems).toHaveLength(0)
      expect(w.emitted('changed')).toBeUndefined()
      await ready(w,translated(secondText,'200.00'))
      importReportWarnings.mockResolvedValueOnce(result);await w.vm.confirmImport()
      expect(importReportWarnings.mock.calls[1][0]).toMatchObject({anchor_key:anchorB,period_start:reportB.period_start,
        items:[expect.objectContaining({current_value:'200.00'})]})
    }finally{w.unmount()}
  })
  it('同一报告数字换账，旧解析不能确认到新账',async()=>{
    const w=view()
    try{
      await ready(w);useAccountStore().setCurrentAccount(12);await flushPromises()
      importReportWarnings.mockResolvedValueOnce(result)
      await w.vm.confirmImport();expect(importReportWarnings).not.toHaveBeenCalled()
      expect(w.vm.editItems).toHaveLength(0)
    }finally{w.unmount()}
  })
})

const draftA={title:'甲说明',body_plain:'甲来源',body_markdown:'甲来源',target_key:'income_statement:IS-1',rule_ids:['RULE-A'],source_refs:[{source_type:'warning',source_id:36}]}
const draftB={title:'乙说明',body_plain:'乙来源',body_markdown:'乙来源',target_key:'income_statement:IS-2',rule_ids:['RULE-B'],source_refs:[{source_type:'warning',source_id:37}]}
const warningB={...warning,id:37,row_code:'IS-2',field_label:'乙项目'}
async function draftView(){
  const w=view()
  await w.setProps({warnings:[warning,warningB]})
  w.vm.importVisible=false
  return w
}
describe('说明草稿预览和写入使用同一警告及真实账套作用域',()=>{
  it('同账甲迟到不能替代乙预览，保存只提交乙依据',async()=>{
    const w=await draftView(),old=deferred()
    try{
      previewReportExplanation.mockReturnValueOnce(old.promise).mockResolvedValueOnce(draftB)
      const a=w.vm.openDraft(w.props('warnings')[0])
      await w.vm.openDraft(w.props('warnings')[1])
      old.resolve(draftA);await a;await flushPromises()
      expect(w.vm.draftForm.title).toBe(draftB.title)
      expect(w.vm.draftForm.body_plain).toBe(draftB.body_plain)
      createReportExplanation.mockResolvedValueOnce({id:70})
      await w.vm.saveDraft()
      expect(createReportExplanation).toHaveBeenCalledTimes(1)
      expect(createReportExplanation).toHaveBeenCalledWith(expect.objectContaining({warning_id:37,
        target_key:draftB.target_key,title:draftB.title,body_plain:draftB.body_plain,
        rule_ids:draftB.rule_ids,source_refs:draftB.source_refs}),
        expect.objectContaining({_boundLedgerUid:book.ledger_uid,_boundAccountId:'11'}))
      expect(w.emitted('changed')).toHaveLength(1)
    }finally{w.unmount()}
  })
  it('切账后旧预览不能重新打开或提交；新账真实当前警告可重新读取',async()=>{
    const w=await draftView(),old=deferred()
    try{
      previewReportExplanation.mockReturnValueOnce(old.promise)
      const a=w.vm.openDraft(w.props('warnings')[0])
      useAccountStore().setCurrentAccount(12);await flushPromises()
      old.resolve(draftA);await a;await flushPromises()
      expect(w.vm.draftVisible).toBe(false)
      await w.vm.saveDraft();expect(createReportExplanation).not.toHaveBeenCalled()
      await w.setProps({warnings:[warningB]})
      previewReportExplanation.mockResolvedValueOnce(draftB)
      await w.vm.openDraft(w.props('warnings')[0])
      expect(previewReportExplanation).toHaveBeenLastCalledWith({warning_id:37},
        expect.objectContaining({_boundLedgerUid:other.ledger_uid,_boundAccountId:'12'}))
      expect(w.vm.draftForm.body_plain).toBe(draftB.body_plain)
    }finally{w.unmount()}
  })
  it('预览后更换属期和警告列表，旧草稿不得提交',async()=>{
    const w=await draftView()
    try{
      previewReportExplanation.mockResolvedValueOnce(draftA)
      await w.vm.openDraft(w.props('warnings')[0])
      await w.setProps({report:reportB,anchorKey:anchorB,warnings:[warningB]})
      await w.vm.saveDraft()
      expect(createReportExplanation).not.toHaveBeenCalled()
      expect(w.vm.draftVisible).toBe(false)
    }finally{w.unmount()}
  })
})

describe('说明草稿预览HTTP六键合同',()=>{
  const valid={title:'合成管理费用说明',body_plain:'合成原文费用尾差',body_markdown:'合成原文费用尾差',
    target_key:'income_statement:IS-14',rule_ids:[],source_refs:[
      {source_type:'user_statement',source_id:'https://example.invalid/synthetic-warning-source'}]}
  it.each(['title','body_plain','body_markdown','target_key','rule_ids','source_refs'])(
    '真实组件拒绝缺失或错类型的%s，当前完整原件仍可恢复',async(field)=>{
      const w=await draftView()
      await w.setProps({warnings:[{...warning,row_code:'IS-14',field_label:'管理费用'}]})
      try{
        const missing={...valid};delete missing[field]
        for(const wrong of [missing,{...valid,[field]:Array.isArray(valid[field])?{}:42}]){
          previewReportExplanation.mockResolvedValueOnce(wrong)
          await w.vm.openDraft(w.props('warnings')[0]);await flushPromises()
          expect(w.vm.draftVisible).toBe(false)
          expect(w.vm.draftPreview).toBeNull()
          await w.vm.saveDraft()
          expect(createReportExplanation).not.toHaveBeenCalled()
        }
        previewReportExplanation.mockResolvedValueOnce(valid)
        await w.vm.openDraft(w.props('warnings')[0]);await flushPromises()
        expect(w.vm.draftVisible).toBe(true)
        expect(w.vm.draftPreview).toEqual(valid)
        createReportExplanation.mockResolvedValueOnce({id:72})
        await w.vm.saveDraft()
        expect(createReportExplanation).toHaveBeenCalledTimes(1)
        expect(createReportExplanation).toHaveBeenCalledWith(expect.objectContaining({...valid,warning_id:36}),
          expect.objectContaining({_boundAccountId:'11',_boundLedgerUid:book.ledger_uid}))
      }finally{w.unmount()}
    })
})
