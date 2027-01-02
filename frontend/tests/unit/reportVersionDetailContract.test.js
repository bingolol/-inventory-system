import { describe, expect, it } from 'vitest'
import { decodeReportVersionDetail } from '../../src/utils/reportVersionDetail'
import actual from './fixtures/reportVersionDetailActual.json'

describe('固定版本真实HTTP返回到前端的字段合同',()=>{
  it.each(['empty','populated','stale'])('真实%s版本一次完整校验、不改原字段',key=>{
    expect(decodeReportVersionDetail(actual[key])).toBe(actual[key])
  })
})

import paths from './fixtures/reportVersionDetailConsumerPaths.json'
import { vi } from 'vitest'
import { markRaw } from 'vue'
import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'
import { createLedgerPinia,testBinding } from '../support/ledger-pinia'
import ReportVersionPanel from '../../src/components/ReportVersionPanel.vue'
import {getReportVersion,listReportVersions,saveReportVersion} from '../../src/api/reportVersions'

vi.mock('../../src/api/reportVersions',()=>({
  getReportVersion:vi.fn(),listReportVersions:vi.fn(),saveReportVersion:vi.fn(),
  attachReportEvidence:vi.fn(),reviewReportEvidence:vi.fn(),declareReportSubmission:vi.fn(),
  recordReportArchive:vi.fn(),downloadReportEvidence:vi.fn(),previewVersionExport:vi.fn(),exportVersion:vi.fn(),
}))
vi.mock('../../src/stores/enums',()=>({useEnumsStore:()=>({fetchEnums:vi.fn(),enums:{}})}))

// Every listed consumed required path has a real HTTP representative. For
// nullable values null is allowed; absent is never silently converted to null.
it.each(paths.map(([sample,path,type])=>[sample,path.join('.'),path,type]))('%s.%s 缺字段与类型漂移拒绝', (sample,_label,path,type)=>{
  const mutate=(kind)=>{
    const copy=structuredClone(actual[sample])
    const parent=path.slice(0,-1).reduce((row,key)=>row[key],copy)
    const key=path.at(-1)
    expect(Object.hasOwn(parent,key)).toBe(true)
    if(kind==='missing')delete parent[key]
    else parent[key]=['str','nullable_str'].includes(type)?42:type==='array'?{}:type==='object'||type==='nullable_object'?[]:'wrong-type'
    return copy
  }
  expect(()=>decodeReportVersionDetail(mutate('missing'))).toThrow()
  expect(()=>decodeReportVersionDetail(mutate('wrong'))).toThrow()
})

it('候选值按实际有值列读取，不猜缺列；畸形列或金额拒绝',()=>{
  const copy=structuredClone(actual.populated)
  const values=copy.evidence[1].candidates[0].values
  expect(typeof values.period_amount).toBe('string')
  delete values.period_amount
  expect(decodeReportVersionDetail(copy)).toBe(copy)
  values.bad_column='1.00'
  expect(()=>decodeReportVersionDetail(copy)).toThrow()
  delete values.bad_column
  values.cumulative_amount=42
  expect(()=>decodeReportVersionDetail(copy)).toThrow()
})

const stubs={
  'el-button':{props:['disabled'],emits:['click'],template:'<button :disabled="disabled" @click="$emit(\'click\')"><slot/></button>'},
  'el-input':{props:['modelValue'],template:'<input :value="modelValue" />'},
  'el-select':{template:'<div><slot/></div>'},'el-option':true,'el-empty':true,
  'el-form-item':{template:'<div><slot/></div>'},
  'el-table':{props:['data'],provide(){return {tableRows:()=>this.data}},template:'<div><slot/></div>'},
  'el-table-column':{props:['prop','label'],inject:['tableRows'],template:'<div><div v-for="(row,i) in tableRows()" :key="i"><slot :row="row">{{row[prop]}}</slot></div></div>'},
}

function checkWireReads(value,path='version'){
  if(value===null||typeof value!=='object')return value
  for(const key of Object.keys(value))value[key]=checkWireReads(value[key],`${path}.${key}`)
  markRaw(value)
  return new Proxy(value,{
    get(target,key){
      // Vue internals, Promise and JSON probes are not wire fields; ordinary
      // array methods/indexing stay native. No application field is exempted.
      if(typeof key==='symbol'||key==='then'||key==='toJSON'||String(key).startsWith('__v_')||
          (Array.isArray(target)&&(key==='length'||/^-?\d+$/.test(String(key))||key in Array.prototype)))return Reflect.get(target,key)
      if(!Object.hasOwn(target,key))throw new Error(`Wire contract missing ${path}.${String(key)}`)
      return target[key]
    },
  })
}

async function mountVersion(value,select=true){
  vi.clearAllMocks()
  listReportVersions.mockResolvedValue({items:[value]})
  getReportVersion.mockResolvedValue(value)
  const router=createRouter({history:createMemoryHistory(),routes:[{path:'/',component:{template:'<div/>'}}]})
  router.push({path:'/',query:select?{version:String(value.id)}:{}})
  await router.isReady()
  const w=mount(ReportVersionPanel,{props:{reportType:value.report_type,date:value.date,fingerprint:'fixture-fingerprint'},
    global:{plugins:[createLedgerPinia(),router],stubs}})
  await flushPromises()
  return w
}

it('真实HTTP完整固定版经过父组件、证据、历史和季度比较实际渲染',async()=>{
  const w=await mountVersion(checkWireReads(structuredClone(actual.populated)))
  try{
    expect(getReportVersion).toHaveBeenCalledWith(actual.populated.id,testBinding)
    const content=w.get('[data-testid="report-version-detail"]').text()
    for(const text of ['报送成功','SYNTHETIC-RECEIPT','10.00','虚构归档盘/版本','虚构历史报表.pdf','23.45','原件第一页管理费用','原件一季','所得税原件','有差异','待核实']){
      expect(content).toContain(text)
    }
    const review=w.findAll('button').find(b=>b.text()==='查看／更正')
    expect(review).toBeTruthy()
    await review.trigger('click');await flushPromises()
    const child=w.get('[data-testid="evidence-review"]')
    expect(child.text()).toContain('虚构历史报表.pdf')
    expect(child.text()).toContain('当前核对第2版')
    expect(child.text()).toContain('12.34')
    expect(child.text()).toContain('23.45')
    expect(child.findAll('input').some(i=>i.element.value==='23.45')).toBe(true)
    expect(child.findAll('option').some(i=>i.text().includes('14 管理费用'))).toBe(true)
    const statement=child.get('select[aria-label="金额1报表"]')
    await statement.setValue('balance_sheet')
    expect(child.findAll('option').some(i=>i.text().includes(actual.populated.snapshot.balance_sheet[0].name))).toBe(true)
    await statement.setValue('cash_flow_statement')
    expect(child.findAll('option').some(i=>i.text().includes(actual.populated.snapshot.cash_flow_statement[0].name))).toBe(true)
    const buttons=w.findAll('button').filter(b=>b.text()==='查看／更正')
    expect(buttons).toHaveLength(3)
    await buttons[1].trigger('click');await flushPromises()
    expect(w.get('[data-testid="evidence-review"]').findAll('input').some(i=>i.element.value==='SYNTHETIC-RECEIPT')).toBe(true)
    await buttons[2].trigger('click');await flushPromises()
    expect(w.get('[data-testid="evidence-review"]').findAll('input').some(i=>i.element.value==='SYNTHETIC-PAYMENT')).toBe(true)
  }finally{w.unmount()}
})

it('三个实际详情站都拒绝坏子字段，合法重新读取和保存不受影响',async()=>{
  const w=await mountVersion(actual.populated)
  try{
    const bad=structuredClone(actual.populated)
    delete bad.history_comparisons[0].rows[0].difference
    getReportVersion.mockResolvedValueOnce(bad)
    await w.vm.$.setupState.refreshDetail();await flushPromises()
    expect(w.find('[data-testid="report-version-detail"]').exists()).toBe(false)
    expect(w.find('[role="alert"]').exists()).toBe(true)
    getReportVersion.mockResolvedValueOnce(actual.populated)
    await w.vm.$.setupState.readSelected();await flushPromises()
    expect(w.find('[data-testid="report-version-detail"]').exists()).toBe(true)
    getReportVersion.mockResolvedValueOnce(bad)
    await w.vm.$.setupState.readSelected();await flushPromises()
    expect(w.find('[data-testid="report-version-detail"]').exists()).toBe(false)
    w.vm.$.setupState.basisNote='明确核算依据'
    saveReportVersion.mockResolvedValueOnce(actual.populated)
    getReportVersion.mockResolvedValueOnce(bad)
    await w.vm.$.setupState.save();await flushPromises()
    expect(w.find('[data-testid="report-version-detail"]').exists()).toBe(false)
    expect(w.text()).toContain('实际版本待核')
    w.vm.$.setupState.basisNote='明确核算依据'
    saveReportVersion.mockResolvedValueOnce(actual.populated)
    getReportVersion.mockResolvedValueOnce(actual.populated)
    await w.vm.$.setupState.save();await flushPromises()
    expect(w.find('[data-testid="report-version-detail"]').exists()).toBe(true)
  }finally{w.unmount()}
})
