import { it, expect, vi, beforeEach, describe } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createLedgerPinia } from '../support/ledger-pinia'
import { today } from '../../src/utils/date'
import DashboardTodo from '../../src/components/DashboardTodo.vue'
import { useAccountStore } from '../../src/stores/account'
import { getBusinessTodos, saveTodoDecision } from '../../src/api/businessTodos'
import { ElMessageBox } from 'element-plus'
vi.mock('../../src/api/businessTodos', () => ({ getBusinessTodos: vi.fn(), saveTodoDecision: vi.fn() }))
vi.mock('../../src/utils/errorHandler', () => ({ handleError: () => ({ message: '待办查询失败' }) }))
vi.mock('element-plus', () => ({ ElMessageBox: { confirm: vi.fn() } }))
beforeEach(() => {
  getBusinessTodos.mockReset()
  saveTodoDecision.mockReset()
  ElMessageBox.confirm.mockReset().mockResolvedValue()
})

function render(props = {}, slots = {}) {
  const pinia = createLedgerPinia()
  const store = useAccountStore(pinia)
  store.setCurrentAccount(1)
  return { store, wrapper: mount(DashboardTodo, { props, slots, global: { plugins: [pinia], directives: { loading: () => {} }, stubs: { 'el-button': { template: '<button><slot /></button>' } } } }) }
}

it('查询失败明确显示，重试成功才显示无待办', async () => {
  getBusinessTodos.mockRejectedValueOnce(new Error('失败')).mockResolvedValueOnce({ account_id: 1, as_of: today(), items: [], active_count: 0 })
  const { wrapper } = render()
  await flushPromises()
  expect(wrapper.text()).toContain('待办查询失败')
  expect(wrapper.text()).not.toContain('暂无待处理事项')
  await wrapper.findAll('button').find(b => b.text() === '刷新待办').trigger('click')
  await flushPromises()
  expect(wrapper.text()).toContain('暂无待处理事项')
  wrapper.unmount()
})

it('切换账本不显示旧账本迟到的待办', async () => {
  let finish
  getBusinessTodos.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    .mockResolvedValueOnce({ account_id: 2, as_of: today(), items: [], active_count: 0 })
  const { store, wrapper } = render()
  store.setCurrentAccount(2)
  await flushPromises()
  finish({ account_id: 1, as_of: today(), items: [{ key: 'old', title: '旧账本不得出现', status: 'deferred', deadline: {} }], active_count: 0 })
  await flushPromises()
  expect(wrapper.text()).not.toContain('旧账本不得出现')
  expect(wrapper.text()).toContain('暂无待处理事项')
  wrapper.unmount()
})

it('切换事项时清空前一事项原因及期限确认', async () => {
  getBusinessTodos.mockResolvedValue({ account_id: 1, as_of: today(), items: ['甲', '乙'].map(key => ({ key, title: key, status: 'pending_confirmation',
    source: {}, taxpayer_identity: { type: 'unverified' }, deadline: { status: 'unverified' } })), active_count: 2 })
  const { wrapper } = render()
  await flushPromises()
  await wrapper.findAll('button').find(b => b.text() === '处理决定').trigger('click')
  await wrapper.get('input[aria-label="待办决定原因"]').setValue('甲的原因')
  await wrapper.get('input[aria-label="期限原始依据"]').setValue('甲的凭证')
  await wrapper.get('input[type="checkbox"]').setValue(true)
  await wrapper.findAll('button').filter(b => b.text() === '处理决定')[1].trigger('click')
  expect(wrapper.get('input[aria-label="待办决定原因"]').element.value).toBe('')
  expect(wrapper.get('input[aria-label="期限原始依据"]').element.value).toBe('')
  expect(wrapper.get('input[type="checkbox"]').element.checked).toBe(false)
  wrapper.unmount()
})

const editableItem = (key) => ({ key, title: `资料 #${key}`, reason: '缺少：产品明细', status: 'pending_confirmation',
  source: {}, taxpayer_identity: { type: 'unverified' }, deadline: { status: 'unverified' } })

it('后台刷新保留正在填写的决定表单与已填内容', async () => {
  getBusinessTodos.mockResolvedValue({ account_id: 1, as_of: today(), items: [editableItem('intake:1')], active_count: 1 })
  const { wrapper } = render()
  await flushPromises()
  await wrapper.findAll('button').find(b => b.text() === '处理决定').trigger('click')
  await wrapper.get('input[aria-label="待办决定原因"]').setValue('正在填写的原因')
  await wrapper.get('input[aria-label="期限原始依据"]').setValue('正在填写的凭证位置')
  await wrapper.get('input[type="checkbox"]').setValue(true)
  await wrapper.findAll('button').find(b => b.text() === '刷新待办').trigger('click')
  await flushPromises()
  expect(wrapper.find('.todo-form').exists()).toBe(true)
  expect(wrapper.get('input[aria-label="待办决定原因"]').element.value).toBe('正在填写的原因')
  expect(wrapper.get('input[aria-label="期限原始依据"]').element.value).toBe('正在填写的凭证位置')
  expect(wrapper.get('input[type="checkbox"]').element.checked).toBe(true)
  wrapper.unmount()
})

it('刷新后提交带的是刷新后那一项的指纹与版本号，不得用开单时的旧快照', async () => {
  const snapshot = (fingerprint, revision) => ({ account_id: 1, as_of: today(), items: [{ key: 'intake:1', title: '资料 #intake:1',
    reason: '缺少：产品明细', status: 'pending_confirmation', fingerprint, decision_revision: revision,
    tax_kind: 'vat', period_start: '2026-09-01', period_end: '2026-09-30', source: {},
    taxpayer_identity: { type: 'small_scale' }, deadline: { status: 'unverified' } }], active_count: 1 })
  getBusinessTodos.mockResolvedValueOnce(snapshot('fp-旧', 0)).mockResolvedValueOnce(snapshot('fp-新', 1))
  const { wrapper } = render()
  await flushPromises()
  await wrapper.findAll('button').find(b => b.text() === '处理决定').trigger('click')
  await wrapper.get('input[aria-label="待办决定原因"]').setValue('填了原因后后台刷新一轮')
  await wrapper.findAll('button').find(b => b.text() === '刷新待办').trigger('click')
  await flushPromises()
  await wrapper.findAll('button').find(b => b.text() === '暂缓处理').trigger('click')
  await flushPromises()
  expect(saveTodoDecision).toHaveBeenCalledTimes(1)
  const payload = saveTodoDecision.mock.calls[0][0]
  expect(payload.expected_fingerprint).toBe('fp-新')
  expect(payload.expected_revision).toBe(1)
  expect(payload.reason).toBe('填了原因后后台刷新一轮')
  wrapper.unmount()
})

const versioned = (fingerprint, revision) => ({ account_id: 1, as_of: today(), items: [{ key: 'intake:1', title: '资料 #intake:1',
  reason: '缺少：产品明细', status: 'pending_confirmation', fingerprint, decision_revision: revision,
  tax_kind: 'vat', period_start: '2026-09-01', period_end: '2026-09-30', source: {},
  taxpayer_identity: { type: 'small_scale' }, deadline: { status: 'unverified' } }], active_count: 1 })

async function openFormWithReason(wrapper) {
  await wrapper.findAll('button').find(b => b.text() === '处理决定').trigger('click')
  await wrapper.get('input[aria-label="待办决定原因"]').setValue('这句理由写到一半')
  await wrapper.findAll('button').find(b => b.text() === '刷新待办').trigger('click')
  await flushPromises()
}

it('内容有变化时先问一次，不确认就不发请求且理由与表单都留着', async () => {
  getBusinessTodos.mockResolvedValueOnce(versioned('fp-旧', 0)).mockResolvedValueOnce(versioned('fp-新', 1))
  const { wrapper } = render()
  await flushPromises()
  await openFormWithReason(wrapper)
  ElMessageBox.confirm.mockRejectedValueOnce('cancel')
  await wrapper.findAll('button').find(b => b.text() === '暂缓处理').trigger('click')
  await flushPromises()
  expect(ElMessageBox.confirm).toHaveBeenCalledTimes(1)
  expect(saveTodoDecision).not.toHaveBeenCalled()
  expect(wrapper.find('.todo-form').exists()).toBe(true)
  expect(wrapper.get('input[aria-label="待办决定原因"]').element.value).toBe('这句理由写到一半')
  const [text, title] = ElMessageBox.confirm.mock.calls[0]
  expect(text).toContain('这句理由写到一半')
  expect(text).toContain('保留')
  expect(title).toBe('待办内容有变化')
  expect(text + title).not.toMatch(/fingerprint|revision|task_key|intake/i)
  wrapper.unmount()
})

it('确认后用刷新后的内容与版本号提交，且该次确认不重复追问', async () => {
  getBusinessTodos.mockResolvedValueOnce(versioned('fp-旧', 0)).mockResolvedValueOnce(versioned('fp-新', 1))
  const { wrapper } = render()
  await flushPromises()
  await openFormWithReason(wrapper)
  await wrapper.findAll('button').find(b => b.text() === '暂缓处理').trigger('click')
  await flushPromises()
  expect(ElMessageBox.confirm).toHaveBeenCalledTimes(1)
  expect(saveTodoDecision).toHaveBeenCalledTimes(1)
  const payload = saveTodoDecision.mock.calls[0][0]
  expect(payload.expected_fingerprint).toBe('fp-新')
  expect(payload.expected_revision).toBe(1)
  wrapper.unmount()
})

it('内容没变时不打断，直接提交', async () => {
  getBusinessTodos.mockResolvedValue(versioned('fp-旧', 0))
  const { wrapper } = render()
  await flushPromises()
  await openFormWithReason(wrapper)
  await wrapper.findAll('button').find(b => b.text() === '暂缓处理').trigger('click')
  await flushPromises()
  expect(ElMessageBox.confirm).not.toHaveBeenCalled()
  expect(saveTodoDecision).toHaveBeenCalledTimes(1)
  wrapper.unmount()
})

it('切换账本必须收起决定表单，不得把编辑态留给新账本', async () => {
  getBusinessTodos.mockResolvedValue({ account_id: 1, as_of: today(), items: [editableItem('intake:1')], active_count: 1 })
  const { store, wrapper } = render()
  await flushPromises()
  await wrapper.findAll('button').find(b => b.text() === '处理决定').trigger('click')
  await wrapper.get('input[aria-label="待办决定原因"]').setValue('上个账本填的原因')
  store.setCurrentAccount(2)
  await flushPromises()
  expect(wrapper.find('.todo-form').exists()).toBe(false)
  store.setCurrentAccount(1)
  await flushPromises()
  await wrapper.findAll('button').find(b => b.text() === '处理决定').trigger('click')
  expect(wrapper.get('input[aria-label="待办决定原因"]').element.value).toBe('')
  wrapper.unmount()
})

it('事项从清单消失时收起表单并明确提示，不静默抽走', async () => {
  getBusinessTodos.mockResolvedValueOnce({ account_id: 1, as_of: today(), items: [editableItem('intake:1')], active_count: 1 })
    .mockResolvedValue({ account_id: 1, as_of: today(), items: [], active_count: 0 })
  const { wrapper } = render()
  await flushPromises()
  await wrapper.findAll('button').find(b => b.text() === '处理决定').trigger('click')
  await wrapper.get('input[aria-label="待办决定原因"]').setValue('填了但事项已完成')
  await wrapper.findAll('button').find(b => b.text() === '刷新待办').trigger('click')
  await flushPromises()
  expect(wrapper.find('.todo-form').exists()).toBe(false)
  expect(wrapper.get('[data-testid="todo-form-closed"]').text()).toContain('资料 #intake:1')
  wrapper.unmount()
})

it('内容漂移导致确认期限失效时，界面明确写出决定已失效', async () => {
  getBusinessTodos.mockResolvedValue({ account_id: 1, as_of: today(), items: [
    { key: 'intake:7', title: '资料 #7 · 虚构发票.pdf', reason: '缺少：确认的含税金额',
      status: 'pending_confirmation', base_status: 'pending_confirmation', decision_stale: true,
      source: {}, taxpayer_identity: { type: 'unverified' },
      deadline: { status: 'unverified', due_on: null, source: '期限来源待核实', overdue: null },
      decision_history: [{ revision: 1, action: 'set_deadline', reason: '按通知核对期限' }],
    },
    { key: 'intake:8', title: '资料 #8 · 暂缓未失效.pdf', reason: '缺少：产品明细',
      status: 'deferred', base_status: 'pending_confirmation', decision_stale: false,
      source: {}, taxpayer_identity: { type: 'unverified' },
      deadline: { status: 'unverified', due_on: null, source: '期限来源待核实', overdue: null },
      decision_history: [{ revision: 1, action: 'defer', reason: '等资料' }],
    },
  ], active_count: 1 })
  const { wrapper } = render()
  await flushPromises()
  const staleRow = wrapper.find('[data-task-key="intake:7"]')
  expect(staleRow.text()).toContain('该决定因内容变化失效')
  expect(staleRow.find('[role="alert"]').attributes('class')).toContain('todo-stale')
  // 暂缓被正常认领时不得出现失效提示（#74 的另一种情形）
  expect(wrapper.find('[data-task-key="intake:8"]').text()).not.toContain('该决定因内容变化失效')
  wrapper.unmount()
})

const todoItem = (key, status) => ({ key, title: `事项 ${key}`, status,
  source: {}, taxpayer_identity: { type: 'unverified' }, deadline: { status: 'unverified' } })
const sevenWithOneDeferred = () => [
  ...[1, 2, 3, 4, 5, 6].map(n => todoItem(`t${n}`, 'pending_confirmation')),
  todoItem('d1', 'deferred'),
]

it('compact 模式首屏最多 3 条未暂缓项，暂缓项不出现', async () => {
  getBusinessTodos.mockResolvedValue({ account_id: 1, as_of: today(), items: sevenWithOneDeferred(), active_count: 6 })
  const { wrapper } = render({ compact: true })
  await flushPromises()
  expect(wrapper.findAll('.todo-item').length).toBe(3)
  // 只截断不重排：接口顺序里的前 3 条未暂缓项可见，第 6 条与暂缓项不可见
  for (let n = 1; n <= 3; n++) expect(wrapper.find(`[data-task-key="t${n}"]`).exists()).toBe(true)
  expect(wrapper.find('[data-task-key="t6"]').exists()).toBe(false)
  expect(wrapper.find('[data-task-key="d1"]').exists()).toBe(false)
  expect(wrapper.findAll('button').find(b => b.text() === '查看全部 7 项（含暂缓 1 项）')).toBeDefined()
  wrapper.unmount()
})

it('compact 模式点查看全部后全部项（含暂缓）出现', async () => {
  getBusinessTodos.mockResolvedValue({ account_id: 1, as_of: today(), items: sevenWithOneDeferred(), active_count: 6 })
  const { wrapper } = render({ compact: true })
  await flushPromises()
  expect(wrapper.findAll('.todo-item').length).toBe(3)
  await wrapper.findAll('button').find(b => b.text().includes('查看全部')).trigger('click')
  await flushPromises()
  expect(wrapper.findAll('.todo-item').length).toBe(7)
  expect(wrapper.find('[data-task-key="t6"]').exists()).toBe(true)
  expect(wrapper.find('[data-task-key="d1"]').exists()).toBe(true)
  wrapper.unmount()
})

it('非 compact（默认）渲染全部项，与旧版一致且不出现查看全部', async () => {
  getBusinessTodos.mockResolvedValue({ account_id: 1, as_of: today(), items: sevenWithOneDeferred(), active_count: 6 })
  const { wrapper } = render()
  await flushPromises()
  expect(wrapper.findAll('.todo-item').length).toBe(7)
  expect(wrapper.find('[data-task-key="t6"]').exists()).toBe(true)
  expect(wrapper.find('[data-task-key="d1"]').exists()).toBe(true)
  expect(wrapper.findAll('button').find(b => b.text().includes('查看全部'))).toBeUndefined()
  wrapper.unmount()
})

it('每条待办的主按钮文案来自 kind 映射，不写死「去核对」', async () => {
  getBusinessTodos.mockResolvedValue({ account_id: 1, as_of: today(), items: [
    { key: 'a', kind: 'missing_facts', title: '甲', status: 'pending_confirmation', route: '/intake?intake=1',
      source: {}, taxpayer_identity: { type: 'unverified' }, deadline: { status: 'unverified' } },
  ], active_count: 1 })
  const { wrapper } = render()
  await flushPromises()
  expect(wrapper.text()).toContain('补齐资料')
  expect(wrapper.findAll('button').some(b => b.text() === '去核对')).toBe(false)
})

it('未知 kind 退回「去核对」且不报错', async () => {
  getBusinessTodos.mockResolvedValue({ account_id: 1, as_of: today(), items: [
    { key: 'b', kind: 'unknown_kind', title: '乙', status: 'pending_confirmation', route: '/intake?intake=2',
      source: {}, taxpayer_identity: { type: 'unverified' }, deadline: { status: 'unverified' } },
  ], active_count: 1 })
  const { wrapper } = render()
  await flushPromises()
  expect(wrapper.findAll('button').some(b => b.text() === '去核对')).toBe(true)
  expect(wrapper.findAll('.todo-error').length).toBe(0)
  wrapper.unmount()
})

it('空态四分：未选账本只提示选账本，不发查询也不暗示查询失败', async () => {
  getBusinessTodos.mockResolvedValue({ account_id: 1, as_of: today(), items: [], active_count: 0 })
  const { store, wrapper } = render()
  store.setCurrentAccount('')
  await flushPromises()
  expect(wrapper.text()).toContain('请先选择要操作的账本')
  expect(wrapper.text()).not.toContain('待办查询失败')
  expect(wrapper.text()).not.toContain('当前账本暂无待处理事项')
  wrapper.unmount()
})

it('空态四分：查询中显示「正在检查待办…」，不提前显示无待办', async () => {
  getBusinessTodos.mockImplementation(() => new Promise(() => {}))
  const { wrapper } = render()
  await flushPromises()
  expect(wrapper.text()).toContain('正在检查待办…')
  expect(wrapper.text()).not.toContain('当前账本暂无待处理事项')
  wrapper.unmount()
})

it('空态四分：查询失败行带完整文案与行内「刷新待办」按钮，不显示无待办', async () => {
  getBusinessTodos.mockRejectedValueOnce(new Error('失败'))
  const { wrapper } = render()
  await flushPromises()
  const alert = wrapper.get('.todo-error')
  expect(alert.text()).toContain('待办查询失败；当前无法判断是否还有未完成事项')
  expect(alert.findAll('button').some(b => b.text() === '刷新待办')).toBe(true)
  expect(wrapper.text()).not.toContain('当前账本暂无待处理事项')
  wrapper.unmount()
})

it('空态四分：确认无待办给出「上传资料」与「记一笔」入口', async () => {
  getBusinessTodos.mockResolvedValue({ account_id: 1, as_of: today(), items: [], active_count: 0 })
  const { wrapper } = render()
  await flushPromises()
  expect(wrapper.text()).toContain('当前账本暂无待处理事项')
  expect(wrapper.findAll('button').some(b => b.text() === '上传资料')).toBe(true)
  expect(wrapper.findAll('button').some(b => b.text() === '记一笔')).toBe(true)
  wrapper.unmount()
})

it('状态筛选保留暂缓事项，重点关注只把已确认逾期列入', async () => {
  getBusinessTodos.mockResolvedValue({ account_id: 1, as_of: today(), active_count: 2, items: [
    { ...editableItem('pending'), deadline: { status: 'unverified', overdue: true } },
    { ...editableItem('late'), deadline: { status: 'confirmed', due_on: '2026-01-01', overdue: true } },
    { ...editableItem('paused'), status: 'deferred' }
  ] })
  const { wrapper } = render({ compact: true })
  await flushPromises()
  expect(wrapper.findAll('.todo-item')).toHaveLength(1)
  expect(wrapper.get('.todo-item').attributes('data-task-key')).toBe('late')
  await wrapper.findAll('button').find(b => b.text().startsWith('重点关注')).trigger('click')
  expect(wrapper.findAll('.todo-item')).toHaveLength(1)
  expect(wrapper.get('.todo-item').attributes('data-task-key')).toBe('late')
  await wrapper.findAll('button').find(b => b.text().startsWith('已暂缓')).trigger('click')
  expect(wrapper.get('.todo-item').attributes('data-task-key')).toBe('paused')
  await wrapper.findAll('button').find(b => b.text().startsWith('全部')).trigger('click')
  expect(wrapper.findAll('.todo-item')).toHaveLength(3)
  wrapper.unmount()
})

it('默认先显示后排的异常待办，只保留一个主要操作，全部入口不漏普通与暂缓事项', async () => {
  const rows = sevenWithOneDeferred()
  rows.splice(6, 0, { ...todoItem('failed', 'execution_failed'), reason: '执行未完成，请核对失败原因' })
  getBusinessTodos.mockResolvedValue({ account_id: 1, as_of: today(), items: rows, active_count: 7 })
  const { wrapper } = render({ compact: true })
  await flushPromises()
  expect(wrapper.findAll('.todo-item')).toHaveLength(1)
  expect(wrapper.get('.primary-task').attributes('data-task-key')).toBe('failed')
  expect(wrapper.get('.primary-reason').text()).toContain('执行未完成')
  expect(wrapper.get('.list-options').attributes('open')).toBeUndefined()
  await wrapper.findAll('button').find(b => b.text().includes('查看全部')).trigger('click')
  expect(wrapper.findAll('.todo-item')).toHaveLength(8)
  wrapper.unmount()
})

it('工作台按业务汇总全部待办，展开后仍可逐项处理并查原文', async () => {
  getBusinessTodos.mockResolvedValue({ account_id: 1, as_of: today(), active_count: 3, items: [
    { ...todoItem('a', 'pending_confirmation'), kind: 'missing_facts', title: '资料 #16 · 很长的原始文件名.pdf' },
    { ...todoItem('b', 'pending_confirmation'), kind: 'missing_facts', title: '资料 #17 · 另一个原始文件名.pdf' },
    { ...todoItem('c', 'pending_execution'), kind: 'unposted', title: '尚未入账原件' },
    { ...todoItem('d', 'deferred'), kind: 'missing_facts' }
  ] })
  const { wrapper } = render({ compact: true, workbench: true })
  await flushPromises()
  expect(wrapper.findAll('.business-task')).toHaveLength(2)
  const summary = wrapper.get('[data-todo-group="missing_facts"]')
  expect(summary.text()).toContain('有 2 份资料还没填完整')
  expect(summary.text()).not.toContain('.pdf')
  expect(wrapper.findAll('.todo-item')).toHaveLength(0)
  await summary.find('button').trigger('click')
  expect(wrapper.findAll('.todo-item')).toHaveLength(2)
  expect(wrapper.get('.todo-evidence').text()).toContain('很长的原始文件名.pdf')
  expect(wrapper.get('.workbench-deferred').text()).toContain('1 项')
  expect(wrapper.emitted('state').at(-1)[0]).toMatchObject({ count: 3, loading: false, error: false })
  wrapper.unmount()
})

it('独立业务状态不随待办加载或失败卸载，确认草稿保留', async () => {
  let fail
  getBusinessTodos.mockImplementationOnce(() => new Promise((resolve, reject) => { fail = reject }))
  const { wrapper } = render({ workbench: true }, { default: '<input aria-label="独立业务状态草稿" />' })
  const input = wrapper.get('[aria-label="独立业务状态草稿"]')
  await input.setValue('正在填写的依据')
  fail(new Error('待办读取失败'))
  await flushPromises()
  expect(wrapper.text()).toContain('待办查询失败')
  expect(wrapper.get('[aria-label="独立业务状态草稿"]').element).toBe(input.element)
  expect(input.element.value).toBe('正在填写的依据')
  getBusinessTodos.mockResolvedValue({ account_id: 1, as_of: today(), items: [], active_count: 0 })
  await wrapper.findAll('button').find(b => b.text() === '刷新待办').trigger('click')
  await flushPromises()
  expect(wrapper.get('[aria-label="独立业务状态草稿"]').element).toBe(input.element)
  wrapper.unmount()
})

describe('待办真实查询时点及确认前后绑定',()=>{
  it('返回其他截至日的空列表不得冒充当前没有待办，真实同日可重试',async()=>{
    getBusinessTodos.mockResolvedValueOnce({account_id:1,as_of:'2001-01-01',items:[],active_count:0})
      .mockResolvedValueOnce({account_id:1,as_of:today(),items:[],active_count:0})
    const {wrapper}=render()
    try{
      await flushPromises()
      expect(wrapper.text()).toContain('待办查询失败')
      expect(wrapper.text()).not.toContain('当前账本暂无待处理事项')
      await wrapper.findAll('button').find(b=>b.text()==='刷新待办').trigger('click');await flushPromises()
      expect(wrapper.text()).toContain('当前账本暂无待处理事项')
    }finally{wrapper.unmount()}
  })
  it('待办确认弹窗在途再次刷新真实指纹，不得将第一次确认套在第三份事实',async()=>{
    getBusinessTodos.mockResolvedValueOnce(versioned('fp-旧',0))
      .mockResolvedValueOnce(versioned('fp-新',1)).mockResolvedValueOnce(versioned('fp-第三',2))
    const {wrapper}=render()
    let confirm
    try{
      await flushPromises();await openFormWithReason(wrapper)
      ElMessageBox.confirm.mockReturnValueOnce(new Promise(r=>{confirm=r}))
      await wrapper.findAll('button').find(b=>b.text()==='暂缓处理').trigger('click');await flushPromises()
      expect(ElMessageBox.confirm).toHaveBeenCalledTimes(1)
      // External refresh can happen while the confirmation dialog is open.
      await wrapper.vm.$.setupState.load();await flushPromises()
      confirm('confirm');await flushPromises()
      expect(saveTodoDecision).not.toHaveBeenCalled()
      expect(wrapper.get('input[aria-label="待办决定原因"]').element.value).toBe('这句理由写到一半')
      await wrapper.findAll('button').find(b=>b.text()==='暂缓处理').trigger('click');await flushPromises()
      expect(ElMessageBox.confirm).toHaveBeenCalledTimes(2)
      expect(saveTodoDecision).toHaveBeenCalledTimes(1)
      expect(saveTodoDecision).toHaveBeenCalledWith(expect.objectContaining({expected_fingerprint:'fp-第三',expected_revision:2}),
        expect.objectContaining({_boundAccountId:'1'}))
    }finally{wrapper.unmount()}
  })
  it('确认在途切账并打开同名待办新表单，旧确认不得写入新账',async()=>{
    getBusinessTodos.mockResolvedValueOnce(versioned('fp-旧',0))
      .mockResolvedValueOnce(versioned('fp-新',1)).mockResolvedValueOnce({ ...versioned('fp-乙',0), account_id:2 })
    const {store,wrapper}=render()
    let confirm
    try{
      await flushPromises();await openFormWithReason(wrapper)
      ElMessageBox.confirm.mockReturnValueOnce(new Promise(r=>{confirm=r}))
      await wrapper.findAll('button').find(b=>b.text()==='暂缓处理').trigger('click');await flushPromises()
      store.setCurrentAccount(2);await flushPromises()
      const edit=wrapper.findAll('button').find(b=>b.text()==='处理决定')
      if(edit.element.disabled){
        // A pending confirmation may lock the new form instead of accepting
        // edits; verify that guard, then still resolve the actual old dialog.
        expect(wrapper.find('.todo-form').exists()).toBe(false)
      }else{
        await edit.trigger('click')
        await wrapper.get('input[aria-label="待办决定原因"]').setValue('乙账新理由')
      }
      confirm('confirm');await flushPromises()
      expect(saveTodoDecision).not.toHaveBeenCalled()
      if(!wrapper.find('.todo-form').exists())
        await wrapper.findAll('button').find(b=>b.text()==='处理决定').trigger('click')
      await wrapper.get('input[aria-label="待办决定原因"]').setValue('乙账明确重新核对理由')
      await wrapper.findAll('button').find(b=>b.text()==='暂缓处理').trigger('click');await flushPromises()
      expect(saveTodoDecision).toHaveBeenCalledTimes(1)
      expect(saveTodoDecision).toHaveBeenCalledWith(expect.objectContaining({expected_fingerprint:'fp-乙',reason:'乙账明确重新核对理由'}),
        expect.objectContaining({_boundAccountId:'2'}))
    }finally{wrapper.unmount()}
  })
})

it('同日期但回读了别的账本待办时不显示或允许处理', async () => {
  getBusinessTodos.mockResolvedValue({ account_id: 2, as_of: today(), active_count: 1,
    items: [editableItem('foreign:1')] })
  const { wrapper } = render()
  await flushPromises()
  expect(wrapper.text()).toContain('待办查询失败')
  expect(wrapper.text()).not.toContain('foreign:1')
  expect(wrapper.findAll('button').some(b => b.text() === '处理决定')).toBe(false)
  wrapper.unmount()
})
