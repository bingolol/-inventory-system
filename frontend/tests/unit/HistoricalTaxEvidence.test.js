import { createLedgerPinia, setTestAccounts } from '../support/ledger-pinia'
import { beforeEach, describe, it, expect, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import HistoricalTaxEvidence from '../../src/views/HistoricalTaxEvidence.vue'
import { useAccountStore } from '../../src/stores/account'
import api from '../../src/api'
vi.mock('../../src/api', () => ({ default: { get: vi.fn(), post: vi.fn() } }))

const stubs = {
  'el-button': { template: '<button><slot /></button>' },
  'el-alert': { props: ['title'], template: '<p>{{ title }}</p>' },
  'el-table': { props: ['data'], template: '<div><span v-for="row in data" :key="row.id">{{ row.tax_name }}</span></div>' },
}

beforeEach(() => {
  api.get.mockReset()
  api.post.mockReset()
})

it('查询失败时提示错误，不当作没有记录；切换账本不展示上一账本的结果', async () => {
  let finish
  api.get.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    .mockRejectedValueOnce(new Error('连接失败'))
  const pinia = createLedgerPinia()
  const store = useAccountStore(pinia)
  setTestAccounts(store, [{ id: 1, name: '虚构甲' }, { id: 2, name: '虚构乙' }])
  store.setCurrentAccount(1)
  const wrapper = mount(HistoricalTaxEvidence, { global: { plugins: [pinia], directives: { loading: () => {} }, stubs } })
  store.setCurrentAccount(2)
  await flushPromises()
  finish({ total: 1, items: [{ id: 1, tax_name: '旧账本税费' }] })
  await flushPromises()
  expect(wrapper.text()).toContain('证据记录读取失败')
  expect(wrapper.text()).not.toContain('旧账本税费')
  wrapper.unmount()
})

it('读取成功时展示接口返回的记录', async () => {
  api.get.mockResolvedValue({ total: 1, items: [{ ...actualEvidence, id: 1, tax_name: '虚构历史税费' }] })
  const pinia = createLedgerPinia()
  const store = useAccountStore(pinia)
  setTestAccounts(store, [{ id: 1, name: '虚构甲' }])
  store.setCurrentAccount(1)
  const wrapper = mount(HistoricalTaxEvidence, { global: { plugins: [pinia], directives: { loading: () => {} }, stubs } })
  await flushPromises()
  expect(wrapper.text()).toContain('虚构历史税费')
  wrapper.unmount()
})

const actualEvidence={id:17,account_id:1,record_type:'payment',tax_name:'合成真实税务证据',
  payment_nature:'tax',period_start:null,period_end:null,amount:null,reported_date:null,payer_date:null,
  payer_name:null,payer_basis:'',source_key:'source:synthetic',source_reference:'合成原件',
  source_position:'第一页',verification_status:'pending',notes:'',supersedes_id:null,
  operator:'fictional',created_at:'2026-05-03T00:00:00'}
const removeField=(row,key)=>Object.fromEntries(Object.entries(row).filter(([field])=>field!==key))
describe('历史税务证据完整读取',()=>{
  it('税务响应契约：合法空金额和空日期以待核原记录显示',async()=>{
    api.get.mockResolvedValue({total:1,items:[actualEvidence]})
    const pinia=createLedgerPinia()
    const w=mount(HistoricalTaxEvidence,{global:{plugins:[pinia],directives:{loading:()=>{}},stubs}})
    try{
      await flushPromises()
      expect(w.vm.rows).toEqual([actualEvidence])
      expect(w.vm.error).toBe('')
      expect(w.text()).toContain(actualEvidence.tax_name)
    }finally{w.unmount()}
  })
  it.each([
    ['外账原件',{total:1,items:[{...actualEvidence,account_id:2}]}],
    ['缺金额原字段',{total:1,items:[removeField(actualEvidence,'amount')]}],
    ['无效原金额',{total:1,items:[{...actualEvidence,amount:'not-a-money'}]}],
    ['重复原件',{total:2,items:[actualEvidence,actualEvidence]}],
    ['缺总数',{items:[actualEvidence]}],
    ...['id','account_id','record_type','tax_name','payment_nature','period_start','period_end','reported_date',
      'payer_date','payer_name','payer_basis','source_reference','source_position','verification_status','notes','supersedes_id']
      .map(key=>['缺真实字段 '+key,{total:1,items:[removeField(actualEvidence,key)]}]),
  ])('税务响应契约：%s不能归入当前证据清单',async(_label,answer)=>{
    api.get.mockResolvedValue(answer)
    const pinia=createLedgerPinia()
    const w=mount(HistoricalTaxEvidence,{global:{plugins:[pinia],directives:{loading:()=>{}},stubs}})
    try{
      await flushPromises()
      expect(w.vm.error).toContain('证据记录读取失败')
      expect(w.vm.rows).toEqual([])
      expect(w.text()).not.toContain(actualEvidence.tax_name)
    }finally{w.unmount()}
  })
})
