import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { fixtureLedger } from './ledgerScopeFixture'
import { useEnumsStore } from '../../src/stores/enums'
import QualificationFacts from '../../src/components/QualificationFacts.vue'
import qualificationApi from '../../src/api/qualification'
import { elTableStub, elTableColumnStub } from '../support/elTableStub'

vi.mock('../../src/api/qualification', () => ({ default: {
  listQualificationFacts: vi.fn(), resolveQualification: vi.fn(),
  createQualificationFact: vi.fn(), updateQualificationFact: vi.fn(), deleteQualificationFact: vi.fn(),
} }))
vi.mock('../../src/utils/errorHandler', async importOriginal => ({ ...await importOriginal(), handleError: vi.fn() }))
const stubs = {
  'el-dialog': { template: '<div><slot/><slot name="footer"/></div>' },
  'el-button': { emits: ['click'], template: '<button @click="$emit(\'click\')"><slot/></button>' },
  'el-alert': { props: ['title'], template: '<div>{{title}}</div>' },
  'el-empty': { props: ['description'], template: '<div>{{description}}</div>' },
  'el-tag': { template: '<span><slot/></span>' },
  'el-table': elTableStub, 'el-table-column': elTableColumnStub,
  'el-form': true, 'el-form-item': true, 'el-radio': true, 'el-radio-group': true,
  'el-input-number': true, 'el-option': true, 'el-select': true, 'el-input': true, FlowGuidance: true,
}
const assessment = {
  status: 'qualified', caliber: 'prepayment', employee_count: 23, total_assets: '180000.00',
  industry_restricted: false, small_micro_declared: true, reject_reason: '',
  missing_fields: [], conflict_notes: [], sources: [],
}
function actualAssessment(refDate,overrides={}){
  const [year,month]=refDate.split('-').map(Number)
  const caliber=month===12?'annual':'prepayment'
  return {...assessment,ref_date:refDate,caliber,sources:[{fact_id:17,caliber,year,quarter:caliber==='annual'?null:Math.ceil(month/3),
    source_file:'合成原表',source_location:'合成第1页',verify_status:'qualified'}],...overrides}
}
const pending = () => {
  let resolve, reject
  const promise = new Promise((ok, fail) => { resolve = ok; reject = fail })
  return { promise, resolve, reject }
}
function page() {
  const { pinia, store } = fixtureLedger()
  useEnumsStore(pinia).enums = { values: {}, labels: { qualification_status: { qualified: '符合资格', pending_review:'资料待核' } } }
  const wrapper = mount(QualificationFacts, { global: { plugins: [pinia], stubs, directives: { loading: {} } } })
  return { wrapper, store }
}
const refresh = wrapper => wrapper.findAll('button').find(btn => btn.text() === '刷新').trigger('click')
beforeEach(() => {
  localStorage.clear()
  vi.resetAllMocks()
  qualificationApi.listQualificationFacts.mockResolvedValue([])
  qualificationApi.resolveQualification.mockImplementation((_account, refDate) => Promise.resolve(actualAssessment(refDate)))
})
afterEach(() => vi.useRealTimers())

describe('期间资格当前状态真实读取', () => {
  it('成功后重新读取失败不能继续将旧资格标为当前', async () => {
    const { wrapper } = page()
    await refresh(wrapper); await flushPromises()
    expect(wrapper.get('.qual-status').text()).toContain('当前适用资格')
    expect(wrapper.get('.qual-status').text()).toContain('符合资格')
    qualificationApi.resolveQualification.mockRejectedValueOnce(new Error('503'))
    await refresh(wrapper); await flushPromises()
    expect(wrapper.get('.qual-status').text()).not.toContain('当前适用资格（')
    expect(wrapper.get('.qual-status').text()).not.toContain('符合资格')
    expect(wrapper.get('.qual-status').text()).toContain('资格状态读取失败')
    wrapper.unmount()
  })

  it('切账立即清除已读旧资格，迟到响应不能污染当前账', async () => {
    const { wrapper, store } = page()
    await refresh(wrapper); await flushPromises()
    expect(wrapper.get('.qual-status').text()).toContain('符合资格')
    const old = pending()
    qualificationApi.resolveQualification.mockReturnValueOnce(old.promise)
    await refresh(wrapper); await flushPromises()
    store.setCurrentAccount(22)
    await flushPromises()
    old.resolve({ ...assessment, ref_date: '2026-09-30' })
    await flushPromises()
    expect(wrapper.get('.qual-status').text()).not.toContain('符合资格')
    expect(wrapper.get('.qual-status').text()).not.toContain('2026-09-30')
    await refresh(wrapper); await flushPromises()
    expect(qualificationApi.resolveQualification.mock.calls.at(-1)[0]).toBe(22)
    expect(wrapper.get('.qual-status').text()).toContain('符合资格')
    wrapper.unmount()
  })

  it('本账连续刷新，旧失败不覆盖当前真实新资格', async () => {
    const { wrapper } = page()
    const old = pending(), latest = pending()
    qualificationApi.resolveQualification.mockReturnValueOnce(old.promise).mockReturnValueOnce(latest.promise)
    await refresh(wrapper)
    await refresh(wrapper)
    const refDate = qualificationApi.resolveQualification.mock.calls[1][1]
    latest.resolve(actualAssessment(refDate,{employee_count:41}))
    await flushPromises()
    expect(wrapper.get('.qual-status').text()).toContain('41')
    old.reject(new Error('旧请求失败'))
    await flushPromises()
    expect(wrapper.get('.qual-status').text()).toContain('41')
    expect(wrapper.get('.qual-status').text()).not.toContain('资格状态读取失败')
    wrapper.unmount()
  })

  it('事实列表读取失败不伪造空列表；独立成功的当前资格仍按真实结果展示', async () => {
    qualificationApi.listQualificationFacts.mockRejectedValueOnce(new Error('事实读取失败'))
    const { wrapper } = page()
    await refresh(wrapper); await flushPromises()
    expect(wrapper.get('[data-testid="qualification-error"]').text()).toContain('不能当作没有登记')
    expect(wrapper.get('.qual-status').text()).toContain('符合资格')
    wrapper.unmount()
  })

  it('响应所属日与请求不一致，即使资格标为符合也必须保持待核', async () => {
    qualificationApi.resolveQualification.mockResolvedValueOnce({ ...assessment, ref_date: '1999-01-01' })
    const { wrapper } = page()
    await refresh(wrapper); await flushPromises()
    expect(wrapper.get('.qual-status').text()).toContain('资格状态读取失败')
    expect(wrapper.get('.qual-status').text()).not.toContain('符合资格')
    wrapper.unmount()
  })

  it('业务本地跨年零点之后查询新年日期而非UTC昨日', async () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date(2027, 0, 1, 0, 15))
    const { wrapper } = page()
    await refresh(wrapper); await flushPromises()
    expect(qualificationApi.resolveQualification).toHaveBeenCalledWith(11, '2027-01-01')
    expect(wrapper.get('.qual-status').text()).toContain('当前适用资格（2027-01-01）')
    wrapper.unmount()
  })
})


describe('资格状态必须有实际DTO事实及原表来源',()=>{
  it.each(['missing-employee','missing-assets','wrong-boolean','wrong-source-year','wrong-source-quarter','wrong-array','qualified-null'])(
    '%s 的合法日期和成功标签不构成可信资格；重读实际事实才恢复',async mode=>{
      const {wrapper}=page()
      try{
        await refresh(wrapper);await flushPromises()
        expect(wrapper.get('.qual-status').text()).toContain('符合资格')
        qualificationApi.resolveQualification.mockImplementationOnce((_account,day)=>{
          const body=actualAssessment(day)
          if(mode==='missing-employee')delete body.employee_count
          if(mode==='missing-assets')delete body.total_assets
          if(mode==='wrong-boolean')body.industry_restricted='false'
          if(mode==='wrong-source-year')body.sources[0].year--
          if(mode==='wrong-source-quarter')body.sources[0].quarter=body.sources[0].quarter===1?2:1
          if(mode==='wrong-array')body.missing_fields=''
          if(mode==='qualified-null')body.total_assets=null
          return Promise.resolve(body)
        })
        await refresh(wrapper);await flushPromises()
        expect(wrapper.get('.qual-status').text()).toContain('资格状态读取失败')
        expect(wrapper.get('.qual-status').text()).not.toContain('符合资格')
        expect(wrapper.get('.qual-status').text()).not.toContain('合成原表')
        await refresh(wrapper);await flushPromises()
        expect(wrapper.get('.qual-status').text()).toContain('符合资格')
        expect(wrapper.get('.qual-status').text()).toContain('合成原表')
        expect(qualificationApi.createQualificationFact).not.toHaveBeenCalled()
        expect(qualificationApi.updateQualificationFact).not.toHaveBeenCalled()
        expect(qualificationApi.deleteQualificationFact).not.toHaveBeenCalled()
      }finally{wrapper.unmount()}
    })
  it('正式待核返回完整null/空来源仍是合法读回，不伪造0或符合资格',async()=>{
    qualificationApi.resolveQualification.mockImplementationOnce((_account,day)=>Promise.resolve(actualAssessment(day,{
      status:'pending_review',employee_count:null,total_assets:null,industry_restricted:null,small_micro_declared:null,
      missing_fields:['从业人数','资产总额','行业限制判定'],sources:[],
    })))
    const {wrapper}=page()
    try{
      await refresh(wrapper);await flushPromises()
      const text=wrapper.get('.qual-status').text()
      expect(text).toContain('资料待核')
      expect(text).toContain('待核字段：从业人数、资产总额、行业限制判定')
      expect(text).not.toContain('符合资格')
      expect(text).not.toContain('资格状态读取失败')
    }finally{wrapper.unmount()}
  })
})
