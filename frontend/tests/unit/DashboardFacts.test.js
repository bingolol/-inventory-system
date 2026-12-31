import { createLedgerScope } from '../../src/utils/ledgerScope'
import { createLedgerPinia, setTestAccounts } from '../support/ledger-pinia'
import { it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import DashboardFacts from '../../src/components/DashboardFacts.vue'
import { useAccountStore } from '../../src/stores/account'
import { confirmProjectLabor } from '../../src/api/projects'
import { useEnumsStore } from '../../src/stores/enums'
import { getBusinessFacts, recordBusinessFact } from '../../src/api/businessFacts'

vi.mock('../../src/api/projects', () => ({ confirmProjectLabor: vi.fn() }))
vi.mock('../../src/api/businessFacts', () => ({ getBusinessFacts: vi.fn(), recordBusinessFact: vi.fn() }))
vi.mock('../../src/utils/errorHandler', () => ({ handleError: () => ({ message: '查询失败' }) }))
beforeEach(() => {
  getBusinessFacts.mockReset()
  recordBusinessFact.mockReset()
  confirmProjectLabor.mockReset()
})

function render(props = {}) {
  const pinia = createLedgerPinia()
  const store = useAccountStore(pinia)
  setTestAccounts(store, [{ id: 1, name: '虚构甲' }])
  store.setCurrentAccount(1)
  return {
    store, pinia,
    wrapper: mount(DashboardFacts, {
      props,
      global: {
        plugins: [pinia],
        directives: { loading: () => {} },
        stubs: { 'el-button': { template: '<button><slot /></button>' } },
      },
    }),
  }
}

const empty = { confirmed: [], unconfirmed: [], conflicts: [], total: 0 }

it('查询失败明确显示，不显示没有事实', async () => {
  getBusinessFacts.mockRejectedValueOnce(new Error('失败')).mockResolvedValueOnce(empty)
  const { wrapper } = render()
  await flushPromises()
  expect(wrapper.text()).toContain('业务事实查询失败')
  expect(wrapper.text()).not.toContain('暂无已登记的业务事实')
  await wrapper.findAll('button').find(b => b.text() === '刷新事实').trigger('click')
  await flushPromises()
  expect(wrapper.text()).toContain('暂无已登记的业务事实')
  wrapper.unmount()
})

it('分开展示已确认、未确认和待核对，并标明来源', async () => {
  getBusinessFacts.mockResolvedValueOnce({
    confirmed: [{ subject_type: 'product', subject_id: 3, subject_name: '维修备件', fact_kind: 'usage',
      fact_label: '领用状态', value: '备用', source: 'recorded', source_label: '用户口述',
      source_detail: '用户口述材料留在公司', basis: '净数量 2 件', updated_at: '2026-10-26T10:00:00', conflict: false }],
    unconfirmed: [{ subject_type: 'product', subject_id: 4, subject_name: '未核对材料', fact_kind: 'usage',
      fact_label: '领用状态', value: '在库', source: 'recorded', source_label: '系统查询',
      source_detail: '账本查询未核对', updated_at: '2026-10-26T11:00:00', conflict: false }],
    conflicts: [{ subject_type: 'product', subject_id: 5, subject_name: '冲突材料', fact_kind: 'usage',
      fact_label: '领用状态', value: '待核对', source: 'conflict', source_label: '人工记录',
      source_detail: '截图显示已出库', conflict: true,
      recorded: { value: '已领用', source_label: '网页截图', updated_at: '2026-10-26T12:00:00', source_detail: '截图' },
      derived: { value: '在库', basis: '净数量 2 件' } }],
    total: 3,
  })
  const { wrapper } = render()
  await flushPromises()
  expect(wrapper.findAll('.fact-group').map(g => g.attributes('open'))).toEqual(['', '', undefined])
  expect(wrapper.text()).toContain('待核对（1）')
  expect(wrapper.text()).toContain('未确认（1）')
  expect(wrapper.text()).toContain('已确认（1）')
  expect(wrapper.text()).toContain('用户口述')
  expect(wrapper.text()).toContain('2026-10-26-10:00')
  expect(wrapper.text()).not.toContain('2026-10-26T10:00:00')
  expect(wrapper.text()).toContain('不自动合并')
  wrapper.unmount()
})

it('登记人工状态必须填写依据并重新读取', async () => {
  getBusinessFacts.mockResolvedValue(empty)
  recordBusinessFact.mockResolvedValue({ ok: true })
  const { wrapper } = render()
  await flushPromises()
  const saveButton = () => wrapper.findAll('button').find(b => b.text() === '保存人工记录')
  expect(saveButton().attributes('disabled')).toBeDefined()
  await wrapper.find('input[aria-label="事实对象编号"]').setValue('3')
  await wrapper.find('input[aria-label="事实来源与依据"]').setValue('用户口述材料备用')
  expect(saveButton().attributes('disabled')).toBeUndefined()
  await saveButton().trigger('click')
  await flushPromises()
  expect(recordBusinessFact).toHaveBeenCalledWith(expect.objectContaining({
    subject_type: 'product', subject_id: 3, fact_kind: 'usage', value: '在库',
    source_type: 'user_statement', source_detail: '用户口述材料备用', confirmed: true,
  }))
  expect(getBusinessFacts).toHaveBeenCalledTimes(2)
  wrapper.unmount()
})

it('切换账本不显示旧账本迟到的数据', async () => {
  let finish
  getBusinessFacts.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    .mockResolvedValueOnce(empty)
  const { store, wrapper } = render()
  setTestAccounts(store, [{ id: 1, name: '虚构甲' }, { id: 2, name: '虚构乙' }])
  store.setCurrentAccount(2)
  await flushPromises()
  finish({ confirmed: [{ subject_type: 'product', subject_id: 9, subject_name: '旧账本事实', fact_kind: 'usage',
    fact_label: '领用状态', value: '在库', source: 'derived', source_label: '系统推导', source_detail: '旧账本',
    conflict: false }], unconfirmed: [], conflicts: [], total: 1 })
  await flushPromises()
  expect(wrapper.text()).not.toContain('旧账本事实')
  wrapper.unmount()
})

it('事实筛选不显示空分组，切换后可找回已确认对象', async () => {
  getBusinessFacts.mockResolvedValue({ ...empty, total: 1, confirmed: [{ subject_type: 'product', subject_id: 1,
    subject_name: '备用材料', fact_kind: 'usage', fact_label: '领用状态', value: '备用', source: 'recorded',
    source_label: '用户口述', source_detail: '原始依据' }] })
  const { wrapper } = render()
  await flushPromises()
  expect(wrapper.findAll('.fact-group')).toHaveLength(1)
  expect(wrapper.get('.fact-evidence').attributes('open')).toBeUndefined()
  await wrapper.findAll('button').find(b => b.text().startsWith('待核对')).trigger('click')
  expect(wrapper.findAll('.fact-item')).toHaveLength(0)
  expect(wrapper.text()).toContain('此状态下没有业务事实')
  await wrapper.findAll('button').find(b => b.text().startsWith('已确认')).trigger('click')
  expect(wrapper.get('.fact-title').text()).toContain('备用材料')
  wrapper.unmount()
})

const pendingLabor = { subject_type: 'project_cost_entry', subject_id: 3, subject_name: '归集行 #3（很长的内部备注）',
  fact_kind: 'labor_engagement', fact_label: '用工性质', value: '用工性质待核', source_label: '用户口述', source_detail: '原始依据' }

it('人工费确认不要求用户输入内部编号，不猜答案，走正式确认接口', async () => {
  getBusinessFacts.mockResolvedValue({ ...empty, total: 1, unconfirmed: [pendingLabor] })
  confirmProjectLabor.mockResolvedValue({ success: true })
  const { wrapper, pinia } = render({ workbench: true })
  const enums = useEnumsStore(pinia)
  enums.$patch({ status: 'success', loadedAccountId: createLedgerScope().key(), enums: { values: { labor_engagement_confirmed: ['一次性劳务', '长期雇佣'] }, labels: {} } })
  await flushPromises()
  expect(wrapper.get('.business-task').text()).toContain('有一笔人工费需要你确认')
  expect(wrapper.get('.business-task').text()).not.toContain('归集行')
  await wrapper.get('.business-task button').trigger('click')
  expect(wrapper.find('[aria-label="事实对象编号"]').exists()).toBe(false)
  expect(wrapper.get('[aria-label="事实状态值"]').element.value).toBe('')
  const save = () => wrapper.findAll('button').find(b => b.text() === '确认并保存')
  expect(save().attributes('disabled')).toBeDefined()
  await wrapper.get('[aria-label="事实状态值"]').setValue('一次性劳务')
  await wrapper.get('[aria-label="事实来源与依据"]').setValue('核对合同及付款记录后确认')
  expect(save().attributes('disabled')).toBeDefined()
  await wrapper.get('input[type="checkbox"]').setValue(true)
  await save().trigger('click')
  await flushPromises()
  expect(confirmProjectLabor).toHaveBeenCalledWith(3, { labor_engagement: '一次性劳务', labor_evidence_source: 'user_statement', labor_evidence_detail: '核对合同及付款记录后确认' })
  expect(recordBusinessFact).not.toHaveBeenCalled()
  wrapper.unmount()
})

it('切换账本关闭已打开的确认草稿，不能带到另一账本保存', async () => {
  getBusinessFacts.mockResolvedValue({ ...empty, total: 1, unconfirmed: [{ ...pendingLabor, fact_kind: 'usage', subject_type: 'product' }] })
  const { wrapper, store } = render({ workbench: true })
  await flushPromises()
  await wrapper.get('.business-task button').trigger('click')
  await wrapper.get('[aria-label="事实来源与依据"]').setValue('旧账本草稿')
  store.setCurrentAccount(2)
  await flushPromises()
  expect(wrapper.text()).not.toContain('确认这条业务记录')
  expect(wrapper.get('[aria-label="事实来源与依据"]').element.value).toBe('')
  expect(recordBusinessFact).not.toHaveBeenCalled()
  expect(confirmProjectLabor).not.toHaveBeenCalled()
  wrapper.unmount()
})

it('工作台原始依据保留已确认记录及待确认记录的更新时间', async () => {
  const updated_at = '2026-10-26T10:00:00'
  getBusinessFacts.mockResolvedValue({ total: 2, confirmed: [{ ...pendingLabor, updated_at }], unconfirmed: [{ ...pendingLabor, subject_id: 4, fact_kind: 'usage', subject_type: 'product', updated_at }], conflicts: [] })
  const { wrapper } = render({ workbench: true })
  await flushPromises()
  expect(wrapper.get('.confirmed-records').text()).toContain('2026-10-26-10:00')
  await wrapper.get('.business-task button').trigger('click')
  expect(wrapper.get('.fact-form').text()).toContain('2026-10-26-10:00')
  wrapper.unmount()
})
