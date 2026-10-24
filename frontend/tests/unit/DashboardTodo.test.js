import { it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia } from 'pinia'
import DashboardTodo from '../../src/components/DashboardTodo.vue'
import { useAccountStore } from '../../src/stores/account'
import { getBusinessTodos } from '../../src/api/businessTodos'
vi.mock('../../src/api/businessTodos', () => ({ getBusinessTodos: vi.fn(), saveTodoDecision: vi.fn() }))
vi.mock('../../src/utils/errorHandler', () => ({ handleError: () => ({ message: '待办查询失败' }) }))
beforeEach(() => getBusinessTodos.mockReset())

function render() {
  const pinia = createPinia()
  const store = useAccountStore(pinia)
  store.setAccounts([{ id: 1, name: '虚构甲' }, { id: 2, name: '虚构乙' }])
  store.setCurrentAccount(1)
  return { store, wrapper: mount(DashboardTodo, { global: { plugins: [pinia], directives: { loading: () => {} }, stubs: { 'el-button': { template: '<button><slot /></button>' } } } }) }
}

it('查询失败明确显示，重试成功才显示无待办', async () => {
  getBusinessTodos.mockRejectedValueOnce(new Error('失败')).mockResolvedValueOnce({ items: [], active_count: 0 })
  const { wrapper } = render()
  await flushPromises()
  expect(wrapper.text()).toContain('待办查询失败')
  expect(wrapper.text()).not.toContain('暂无未完成待办')
  await wrapper.findAll('button').find(b => b.text() === '刷新待办').trigger('click')
  await flushPromises()
  expect(wrapper.text()).toContain('暂无未完成待办')
  wrapper.unmount()
})

it('切换账本不显示旧账本迟到的待办', async () => {
  let finish
  getBusinessTodos.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    .mockResolvedValueOnce({ items: [], active_count: 0 })
  const { store, wrapper } = render()
  store.setCurrentAccount(2)
  await flushPromises()
  finish({ items: [{ key: 'old', title: '旧账本不得出现', status: 'deferred', deadline: {} }], active_count: 0 })
  await flushPromises()
  expect(wrapper.text()).not.toContain('旧账本不得出现')
  expect(wrapper.text()).toContain('暂无未完成待办')
  wrapper.unmount()
})

it('切换事项时清空前一事项原因及期限确认', async () => {
  getBusinessTodos.mockResolvedValue({ items: ['甲', '乙'].map(key => ({ key, title: key, status: 'pending_confirmation',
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
