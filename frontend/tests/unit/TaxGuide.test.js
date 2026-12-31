import { createLedgerPinia, setTestAccounts } from '../support/ledger-pinia'
import { describe, it, expect, vi, beforeEach, beforeAll, afterAll } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import TaxGuide from '../../src/views/TaxGuide.vue'
import { useAccountStore } from '../../src/stores/account'
import { loadTaxGuideContext } from '../../src/utils/taxGuideContext'
import { getBusinessTodos } from '../../src/api/businessTodos'
import { monthClosePreview } from '../../src/api/finance'
import { listReportVersions } from '../../src/api/reportVersions'
import { getPaymentDifferences } from '../../src/api/taxDeclaration'

vi.mock('../../src/utils/taxGuideContext', async importOriginal => ({
  ...await importOriginal(), loadTaxGuideContext: vi.fn()
}))
vi.mock('../../src/api/businessTodos', () => ({ getBusinessTodos: vi.fn() }))
vi.mock('../../src/api/finance', () => ({ monthClosePreview: vi.fn() }))
vi.mock('../../src/api/reportVersions', () => ({ listReportVersions: vi.fn() }))
vi.mock('../../src/api/taxDeclaration', () => ({ getPaymentDifferences: vi.fn() }))

beforeEach(() => {
  // store 初始化读 localStorage.currentAccountId；同文件前序用例会写入，须清掉避免 canRead 假真
  localStorage.clear()
  loadTaxGuideContext.mockReset().mockResolvedValue({ scope: '模拟账本数据', metrics: [], next: '请核对平台', note: '读取已有记录', records: [] })
  getBusinessTodos.mockReset().mockResolvedValue({ items: [], active_count: 0, note: '' })
  monthClosePreview.mockReset().mockResolvedValue({ blockers: [], can_close: true })
  listReportVersions.mockReset().mockResolvedValue({ items: [] })
  getPaymentDifferences.mockReset().mockResolvedValue({ rows: [], counts: { rows: 0, matched: 0, unmatched: 0 }, notes: [] })
})

// 四段状态的「查看依据」用 el-button（应用内全局注册）；测试里用可转发 click 的替身
const elStubs = { 'el-button': { template: '<button type="button" @click="$emit(\'click\')"><slot /></button>' } }

// 挂到 document 上，保证 rememberPosition/恢复定位能 getElementById 找到模块
async function mountGuide(path = '/period-end-tax?tab=guide&guidePeriod=2026-09', taxpayerType = 'general') {
  const pinia = createLedgerPinia()
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }] })
  await router.push(path)
  const store = useAccountStore(pinia)
  setTestAccounts(store, [{ id: 1, name: '测试账本', taxpayer_type: taxpayerType }])
  store.setCurrentAccount(1)
  const wrapper = mount(TaxGuide, { attachTo: document.body, global: { plugins: [pinia, router], stubs: elStubs } })
  await flushPromises()
  return { wrapper, router }
}

const stageState = (wrapper, key) => wrapper.find(`[data-stage="${key}"] .stage-state`).text()

describe('办税引导', () => {
  it('经营者可以从进项确认切换到工资个税，并查看来源与核对要求', async () => {
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }] })
    await router.push('/period-end-tax?tab=guide')
    const wrapper = mount(TaxGuide, { global: { plugins: [createLedgerPinia(), router], stubs: elStubs } })
    expect(wrapper.text()).toContain('进项用途确认')
    expect(wrapper.text()).toContain('四川当前菜单待核实')
    expect(wrapper.text()).toContain('不会代替税务平台提交申报')
    await wrapper.get('button[data-topic="salary"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('h2').text()).toContain('工资个税申报')
    expect(wrapper.text()).toContain('自然人电子税务局')
    expect(wrapper.text()).toContain('申报成功不等于缴款成功')
    const sources = wrapper.findAll('a[target="_blank"]')
    expect(sources.length).toBeGreaterThan(0)
    for (const source of sources) {
      expect(new URL(source.attributes('href')).hostname).toMatch(/(^|\.)chinatax\.gov\.cn$/)
      expect(source.attributes('rel')).toContain('noopener')
    }
    wrapper.unmount()
  })

  it('四项引导均能显示操作与官方来源，系统检查入口可导航', async () => {
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }] })
    await router.push('/period-end-tax?tab=guide')
    const wrapper = mount(TaxGuide, { global: { plugins: [createLedgerPinia(), router], stubs: elStubs } })
    for (const topic of ['input', 'vat', 'income', 'salary']) {
      await wrapper.get(`button[data-topic="${topic}"]`).trigger('click')
      await flushPromises()
      expect(wrapper.findAll('.operation-steps li')).toHaveLength(4)
      expect(wrapper.text()).toContain('公开资料查阅：2026-10-23')
      expect(wrapper.text()).toContain('四川当前菜单待核实')
      expect(wrapper.findAll('.source-row a').length).toBeGreaterThan(0)
    }
    await wrapper.get('button[data-topic="vat"]').trigger('click')
    await flushPromises()
    await wrapper.findAll('a').find(a => a.text().includes('打开税务报表')).trigger('click')
    await router.isReady()
    await vi.waitFor(() => expect(router.currentRoute.value.query.tab).toBe('tax'))
    wrapper.unmount()
  })

  it('小规模账本可读数据并显示征收率说明，切回一般纳税人后提示移除', async () => {
    const pinia = createLedgerPinia()
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }] })
    const wrapper = mount(TaxGuide, { global: { plugins: [pinia, router], stubs: elStubs } })
    const store = useAccountStore(pinia)
    setTestAccounts(store, [{ id: 1, taxpayer_type: 'small_scale' }, { id: 2, taxpayer_type: 'general' }])
    store.setCurrentAccount(1)
    await flushPromises()
    expect(wrapper.text()).toContain('当前是小规模纳税人账本：进项抵扣类指引不适用，增值税按征收率申报')
    expect(wrapper.text()).toContain('模拟账本数据')
    expect(wrapper.text()).not.toContain('请先在左侧选择要核对的账本。')
    store.setCurrentAccount(2)
    await flushPromises()
    expect(wrapper.text()).not.toContain('当前是小规模纳税人账本')
    wrapper.unmount()
  })

  it('切换账本后忽略旧账本迟到结果，读取失败不显示旧金额', async () => {
    let finishOld
    loadTaxGuideContext.mockImplementationOnce(() => new Promise(resolve => { finishOld = resolve }))
    const pinia = createLedgerPinia()
    const store = useAccountStore(pinia)
    setTestAccounts(store, [{ id: 1, name: '旧账本', taxpayer_type: 'general' }, { id: 2, name: '新账本', taxpayer_type: 'general' }])
    store.setCurrentAccount(1)
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }] })
    await router.push('/period-end-tax?tab=guide&guidePeriod=2026-09')
    const wrapper = mount(TaxGuide, { global: { plugins: [pinia, router], stubs: elStubs } })
    store.setCurrentAccount(2)
    await flushPromises()
    finishOld({ scope: '旧账本金额不得显示', metrics: [], next: '', note: '', records: [] })
    await flushPromises()
    expect(wrapper.text()).toContain('新账本')
    expect(wrapper.text()).not.toContain('旧账本金额不得显示')
    loadTaxGuideContext.mockRejectedValueOnce(new Error('失败'))
    await wrapper.findAll('button').find(b => b.text().includes('重新读取账本数据')).trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('账本数据读取失败')
    expect(wrapper.text()).not.toContain('模拟账本数据')
    wrapper.unmount()
  })
})

describe('办税身份适配（T3.2）', () => {
  it('未选账本时提示先选账本，四段进度区块不渲染', async () => {
    const pinia = createPinia()
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }] })
    await router.push('/period-end-tax?tab=guide')
    const wrapper = mount(TaxGuide, { global: { plugins: [pinia, router], stubs: elStubs } })
    expect(wrapper.text()).toContain('请先在左侧选择要核对的账本。')
    expect(wrapper.text()).not.toContain('先选择并确认一般纳税人账本')
    expect(wrapper.find('.tax-stages').exists()).toBe(false)
    wrapper.unmount()
  })

  it('identityNote 三态：一般纳税人不提示，小规模给征收率说明，未确认提示核实身份', async () => {
    const general = await mountGuide('/period-end-tax?tab=guide&guidePeriod=2026-09', 'general')
    expect(general.wrapper.text()).not.toContain('小规模纳税人账本：')
    expect(general.wrapper.text()).not.toContain('账本身份未确认')
    general.wrapper.unmount()

    const small = await mountGuide('/period-end-tax?tab=guide&guidePeriod=2026-09', 'small_scale')
    expect(small.wrapper.text()).toContain('当前是小规模纳税人账本：进项抵扣类指引不适用，增值税按征收率申报')
    expect(small.wrapper.text()).not.toContain('请先在左侧选择要核对的账本。')
    expect(small.wrapper.text()).toContain('模拟账本数据')
    small.wrapper.unmount()

    const unknown = await mountGuide('/period-end-tax?tab=guide&guidePeriod=2026-09', '')
    expect(unknown.wrapper.text()).toContain('账本身份未确认：指引按通用流程展示')
    expect(unknown.wrapper.text()).toContain('模拟账本数据')
    unknown.wrapper.unmount()
  })
})

describe('办税四段状态（T3.3）', () => {
  it('各段显示接口状态：待办与阻断计数、导出、报送凭据、缴款核对', async () => {
    getBusinessTodos.mockResolvedValue({ items: [{ key: 'k', title: '补录发票', status: 'pending_execution' }], active_count: 2, note: '' })
    monthClosePreview.mockResolvedValue({ blockers: [{ code: 'bank', message: '银行调节表未确认', source: 'bank' }], can_close: false })
    listReportVersions.mockResolvedValue({ items: [{
      id: 5, period_start: '2026-09-01', period_end: '2026-09-30',
      status_chain: [
        { key: 'exported', label: '已导出', state: 'exported', detail: { count: 1, files: [{ filename: '利润表.pdf' }] } },
        { key: 'submitted', label: '已申报', state: 'confirmed', detail: { evidence_status: 'receipt_confirmed', declarations: [] } },
      ],
    }] })
    getPaymentDifferences.mockResolvedValue({ rows: [
      { tax_type: 'vat', tax_type_label: '增值税', period: '2026-09', status: 'matched', status_label: '申报与实缴一致' },
    ], counts: { rows: 1, matched: 1, unmatched: 0 }, notes: [] })
    const { wrapper } = await mountGuide('/period-end-tax?tab=guide&guidePeriod=2026-09')
    expect(stageState(wrapper, 'prepared')).toBe('业务待办 2 项，月结预检阻断 1 项')
    expect(stageState(wrapper, 'exported')).toBe('已导出')
    expect(stageState(wrapper, 'receipt')).toBe('已申报（回执已确认）')
    expect(stageState(wrapper, 'payment')).toBe('增值税申报与实缴一致')
    expect(wrapper.find('[data-stage="payment"] .stage-state').classes()).toContain('success')
    wrapper.unmount()
  })

  it('任一来源取数失败显示「取数失败」，四段都不出现「已完成」', async () => {
    getBusinessTodos.mockRejectedValue(new Error('网络失败'))
    monthClosePreview.mockRejectedValue(new Error('网络失败'))
    listReportVersions.mockRejectedValue(new Error('网络失败'))
    getPaymentDifferences.mockRejectedValue(new Error('网络失败'))
    const { wrapper } = await mountGuide('/period-end-tax?tab=guide&guidePeriod=2026-09')
    const states = ['prepared', 'exported', 'receipt', 'payment'].map(key => stageState(wrapper, key))
    expect(states).toEqual(['取数失败', '取数失败', '取数失败', '取数失败'])
    wrapper.unmount()
  })

  it('接口正常返回但本期无记录时显示「待核实」，空清单不当作已完成', async () => {
    const { wrapper } = await mountGuide('/period-end-tax?tab=guide&guidePeriod=2026-09')
    const states = ['prepared', 'exported', 'receipt', 'payment'].map(key => stageState(wrapper, key))
    expect(states).toEqual(['待核实', '待核实', '待核实', '待核实'])
    expect(states.join('；')).not.toContain('已完成')
    wrapper.unmount()
  })

  it('缴款差异按属期精确匹配，季度行不冒充本月记录', async () => {
    getPaymentDifferences.mockResolvedValue({ rows: [
      { tax_type: 'income_tax', tax_type_label: '企业所得税', period: '2026-Q3', status: 'unmatched', status_label: '申报与实缴未匹配' },
    ], counts: {}, notes: [] })
    const { wrapper } = await mountGuide('/period-end-tax?tab=guide&guidePeriod=2026-09')
    expect(stageState(wrapper, 'payment')).toBe('待核实')
    wrapper.unmount()
  })

  it('查看依据跳转带 from=guide、guidePeriod、guideTopic；缴款段另带 period', async () => {
    const { wrapper, router } = await mountGuide('/period-end-tax?tab=guide&guidePeriod=2026-09&guideTopic=vat')
    await wrapper.find('[data-stage="payment"] button').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/tax-payment-register')
    expect(router.currentRoute.value.query).toMatchObject({ from: 'guide', guidePeriod: '2026-09', guideTopic: 'vat', period: '2026-09' })
    wrapper.unmount()

    const second = await mountGuide('/period-end-tax?tab=guide&guidePeriod=2026-09&guideTopic=vat')
    await second.wrapper.find('[data-stage="exported"] button').trigger('click')
    await flushPromises()
    expect(second.router.currentRoute.value.path).toBe('/report-filling')
    expect(second.router.currentRoute.value.query).toMatchObject({ from: 'guide', guidePeriod: '2026-09', guideTopic: 'vat' })
    expect(second.router.currentRoute.value.query.period).toBeUndefined()
    second.wrapper.unmount()
  })
})

describe('办税返回位置记忆（T3.4）', () => {
  const scrolledInto = []
  beforeAll(() => {
    Element.prototype.scrollIntoView = function record() { scrolledInto.push(this.id) }
  })
  afterAll(() => { delete Element.prototype.scrollIntoView })
  beforeEach(() => { sessionStorage.clear(); scrolledInto.length = 0 })

  it('点击引导内跳转链接前，把当前事项与视口内第一个模块写入 sessionStorage', async () => {
    const { wrapper } = await mountGuide('/period-end-tax?tab=guide&guidePeriod=2026-09&guideTopic=vat')
    const link = wrapper.findAll('.guide-links a').find(node => node.text().includes('核对销售记录'))
    expect(link).toBeTruthy()
    await link.trigger('click')
    await flushPromises()
    expect(JSON.parse(sessionStorage.getItem('tax-guide-position'))).toEqual({ topic: 'vat', moduleId: 'guide-context' })
    wrapper.unmount()
  })

  it('同事项返回时恢复模块位置；不同事项不恢复', async () => {
    sessionStorage.setItem('tax-guide-position', JSON.stringify({ topic: 'vat', moduleId: 'guide-operation' }))
    const first = await mountGuide('/period-end-tax?tab=guide&guidePeriod=2026-09&guideTopic=vat')
    expect(scrolledInto).toEqual(['guide-operation'])
    first.wrapper.unmount()

    scrolledInto.length = 0
    sessionStorage.setItem('tax-guide-position', JSON.stringify({ topic: 'input', moduleId: 'guide-operation' }))
    const second = await mountGuide('/period-end-tax?tab=guide&guidePeriod=2026-09&guideTopic=vat')
    expect(scrolledInto).toEqual([])
    second.wrapper.unmount()
  })
})
