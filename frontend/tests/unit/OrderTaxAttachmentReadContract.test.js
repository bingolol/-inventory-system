import {beforeEach,describe,expect,it,vi} from 'vitest'
import {defineComponent} from 'vue'
import {mount} from '@vue/test-utils'
import {fixtureLedger} from './ledgerScopeFixture'
import {useTaxVersionScope} from '../../src/composables/useTaxVersionScope'
import {useEnumsStore} from '../../src/stores/enums'
import {getDeclarationVersions} from '../../src/api/taxDeclaration'
import commonApi from '../../src/api/common'

vi.mock('../../src/api/taxDeclaration',async importOriginal=>({...await importOriginal(),getDeclarationVersions:vi.fn()}))
vi.mock('../../src/api/common',()=>{
 const getEnums=vi.fn()
 return {default:{getEnums},getEnums}
})

const period='2026-Q2'
const prior={id:51,account_id:11,period,is_current:false}
const current={id:52,account_id:11,period,is_current:true}
const ScopeView=defineComponent({
 setup(){return {binding:useTaxVersionScope()}},
 template:'<div />',
})
beforeEach(()=>{localStorage.clear();vi.resetAllMocks()})
function taxPage(){
 const {pinia,store}=fixtureLedger()
 const w=mount(ScopeView,{global:{plugins:[pinia]}})
 return {w,store,binding:w.vm.binding}
}

describe('真实申报版本数组的前端消费',()=>{
 it.each([
  ['vat',{declared_vat_l1:100.12}],
  ['surcharge',{urban_construction_tax_l1:7.12}],
  ['income_tax',{actual_tax_payable_l1:12.34}],
 ])('%s：完整实际版本保留原值，并只接受实际当前行',async(kind,amount)=>{
  const {w,binding}=taxPage()
  try{
   const rows=[{...prior,...amount},{...current,...amount}]
   getDeclarationVersions.mockResolvedValueOnce(rows)
   const mapped=kind==='vat'?{vat_suggested:null,vat_declared:100.12,total_revenue:null}
     :kind==='surcharge'?{urban_construction_tax:7.12,education_surcharge:null,local_education_surcharge:null}:{}
   const expected=rows.map(row=>({...row,...mapped}))
   expect(await binding.versions(kind,period,binding.capture())).toEqual({rows:expected,current:expected[1]})
   expect(getDeclarationVersions).toHaveBeenCalledWith(kind,period,expect.objectContaining({_boundLedgerUid:'a'.repeat(32)}))
  }finally{w.unmount()}
 })
 it.each([
  ['root',{items:[current]}],
  ['id',[{...current,id:undefined}]],
  ['period',[{...current,period:undefined}]],
  ['other-account',[{...current,account_id:22}]],
  ['current-flag',[{...current,is_current:undefined}]],
  ['duplicate-current',[current,{...prior,is_current:true}]],
  ['duplicate-id',[current,{...prior,id:current.id}]],
 ])('错误版本键/归属 %s 不生成可用原次',async(_label,mutant)=>{
  const {w,binding}=taxPage()
  try{
   getDeclarationVersions.mockResolvedValueOnce(mutant)
   await expect(binding.versions('vat',period,binding.capture())).rejects.toThrow()
   expect(getDeclarationVersions).toHaveBeenCalledTimes(1)
  }finally{w.unmount()}
 })
 it('实际授权改变后，旧scope不发读请求',async()=>{
  const {w,store,binding}=taxPage()
  try{
   const old=binding.capture()
   store.setCurrentAccount(22)
   await expect(binding.versions('vat',period,old)).rejects.toThrow()
   expect(getDeclarationVersions).not.toHaveBeenCalled()
  }finally{w.unmount()}
 })
})

describe('真实全局枚举载荷经过 store 与现成解码器',()=>{
 // Match the actual backend domains: declaration_tax_type is the three-kind
 // subset without a label table; payment_tax_type includes IIT and real labels.
 const valid={values:{declaration_tax_type:['vat','surcharge','income_tax'],
                      payment_tax_type:['vat','surcharge','income_tax','iit']},
              labels:{payment_tax_type:{vat:'增值税',surcharge:'附加税',income_tax:'企业所得税',iit:'个人所得税'}}}
 it('实际 values/labels 一起读取，不自行造或交换值域',async()=>{
  fixtureLedger()
  commonApi.getEnums.mockResolvedValueOnce(valid)
  const store=useEnumsStore()
  await store.fetchEnums()
  expect(store.loaded).toBe(true)
  expect(store.enums.values).toEqual(valid.values)
  expect(store.enums.labels).toEqual({...valid.labels,declaration_tax_type:{}})
  expect(store.getValues('declaration_tax_type')).toEqual(valid.values.declaration_tax_type)
  expect(store.getLabel('declaration_tax_type','vat')).toBe('vat')
  expect(store.getLabel('payment_tax_type','vat')).toBe('增值税')
  expect(commonApi.getEnums).toHaveBeenCalledTimes(1)
 })
 it.each([
  ['wrong-root',{data:valid}],
  ['wrong-values',{...valid,values:[]}],
  ['wrong-labels',{...valid,labels:[]}],
  ['foreign-label',{...valid,labels:{declaration_tax_type:{unlisted:'未知'}}}],
 ])('实际载荷错误 %s 不发布已加载状态',async(_label,mutant)=>{
  fixtureLedger()
  commonApi.getEnums.mockResolvedValueOnce(mutant)
  const store=useEnumsStore()
  await store.fetchEnums()
  expect(store.loaded).toBe(false)
  expect(store.isError).toBe(true)
  expect(store.enums).toBeNull()
  expect(commonApi.getEnums).toHaveBeenCalledTimes(1)
 })
})
