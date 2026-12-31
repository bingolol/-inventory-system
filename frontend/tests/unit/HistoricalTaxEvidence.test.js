import { createLedgerPinia, setTestAccounts } from '../support/ledger-pinia'
import { beforeEach, it, expect, vi } from 'vitest'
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
  api.get.mockResolvedValue({ total: 1, items: [{ id: 1, tax_name: '虚构历史税费' }] })
  const pinia = createLedgerPinia()
  const store = useAccountStore(pinia)
  setTestAccounts(store, [{ id: 1, name: '虚构甲' }])
  store.setCurrentAccount(1)
  const wrapper = mount(HistoricalTaxEvidence, { global: { plugins: [pinia], directives: { loading: () => {} }, stubs } })
  await flushPromises()
  expect(wrapper.text()).toContain('虚构历史税费')
  wrapper.unmount()
})
