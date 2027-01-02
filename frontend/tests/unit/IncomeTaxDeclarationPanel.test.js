import {beforeEach,describe,it,expect,vi} from 'vitest'
import {mount,flushPromises} from '@vue/test-utils'
import {ElMessage,ElMessageBox} from 'element-plus'
import {createLedgerPinia} from '../support/ledger-pinia'
import Panel from '../../src/components/IncomeTaxDeclarationPanel.vue'
import {getDeclarationVersions,declareIncomeTax} from '../../src/api/taxDeclaration'

vi.mock('../../src/api/taxDeclaration',async importOriginal=>{
  const actual=await importOriginal()
  return {...actual,getDeclarationVersions:vi.fn(),declareIncomeTax:vi.fn()}
})

const actualAmounts={declared_prepaid_cumulative:0,tax_supplement:100,actual_tax_payable:100,
  reduction_amount:0,special_business_prepaid:0}
const old={id:7,account_id:1,period:'2026-Q2',is_current:true,supersedes_id:null,
  declared_prepaid_cumulative_l1:0,tax_supplement_l1:80,actual_tax_payable_l1:80,reduction_amount_l1:0,
  special_business_prepaid_l1:0,declared_at:'2026-07-15T00:00:00',source_evidence:'合成原证据',revision_reason:null,
  form_version:'A200000',notes:''}
const next={...old,id:9,supersedes_id:7,tax_supplement_l1:100,actual_tax_payable_l1:100,
  declared_at:'2026-07-16T00:00:00',source_evidence:'合成实际更新证据',revision_reason:'合成实际更正'}
const stubs={FlowGuidance:true,TaxVersionHistory:true,'el-card':{template:'<div><slot name="header"/><slot/></div>'},
  'el-alert':true,'el-button':{template:'<button><slot/></button>'},
  'el-dialog':{template:'<div><slot/><slot name="footer"/></div>'},
  'el-form':{template:'<form><slot/></form>'},'el-form-item':{template:'<div><slot/></div>'},
  'el-input-number':true,'el-input':true,'el-date-picker':true}

beforeEach(()=>vi.resetAllMocks())

describe('企业所得税实际申报版本回执',()=>{
  it.each([
    ['现版本正控',{ok:true,data:{id:9,system_estimate:{actual_tax_payable:'88.00'}}},true,false],
    ['缺成功事实',{data:{id:9}},false,false],
    ['失败信封',{ok:false,data:{id:9}},false,false],
    ['缺版本编号',{ok:true,data:{}},false,false],
    ['文本编号',{ok:true,data:{id:'9'}},false,false],
    ['布尔编号',{ok:true,data:{id:true}},false,false],
    ['零编号',{ok:true,data:{id:0}},false,false],
    ['其他真实原次',{ok:true,data:{id:99}},false,false],
    ['错误层级',{ok:true,id:9},false,false],
    ['原版本历史重放',{ok:true,data:{id:9,replayed:true,state:'historical'}},false,true],
  ])('%s必须与权威本地回读一致才可显示已核实',async(_label,receipt,successful,historical)=>{
    let history=[old]
    getDeclarationVersions.mockImplementation(async()=>history)
    declareIncomeTax.mockImplementationOnce(async()=>{
      history=[{...old,is_current:false},{...next,is_current:!historical},
        ...(historical?[{...next,id:10,supersedes_id:9,is_current:true}]:[])]
      return receipt
    })
    const confirm=vi.spyOn(ElMessageBox,'confirm').mockResolvedValue()
    const success=vi.spyOn(ElMessage,'success').mockImplementation(()=>{})
    const warning=vi.spyOn(ElMessage,'warning').mockImplementation(()=>{})
    const w=mount(Panel,{props:{period:'2026-Q2'},global:{plugins:[createLedgerPinia()],stubs}})
    try{
      await flushPromises()
      w.vm.open()
      Object.assign(w.vm.draft,{...actualAmounts,declared_at:'2026-07-16',
        source_evidence:next.source_evidence,revision_reason:next.revision_reason})
      await w.vm.save()
      expect(declareIncomeTax).toHaveBeenCalledTimes(1)
      expect(declareIncomeTax).toHaveBeenCalledWith('2026-Q2',
        expect.objectContaining({expected_current_id:7,actual_tax_payable:100,tax_supplement:100}),
        true,expect.objectContaining({_boundAccountId:'1'}))
      if(successful)expect(success).toHaveBeenCalledWith(expect.stringContaining('已核实本地实际申报版本 #9'))
      else{
        expect(success).not.toHaveBeenCalled()
        expect(warning).toHaveBeenCalledWith(expect.stringContaining(historical?'已保存为历史':'真实版本尚未核实'))
      }
      expect(getDeclarationVersions).toHaveBeenCalledWith('income_tax','2026-Q2',expect.objectContaining({_boundAccountId:'1'}))
    }finally{w.unmount();confirm.mockRestore();success.mockRestore();warning.mockRestore()}
  })
})
