import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import BankReconcile from '../../src/views/BankReconcile.vue'

vi.mock('../../src/api/bankReconcile', () => ({
  default: { getReconciliation: vi.fn(), reconcileBank: vi.fn() },
}))
vi.mock('../../src/api/common', () => ({
  default: { getEnums: vi.fn() },
}))

import bankApi from '../../src/api/bankReconcile'
import commonApi from '../../src/api/common'

let page

beforeEach(() => {
  localStorage.clear()
  vi.clearAllMocks()
  commonApi.getEnums.mockResolvedValue({ values: {}, labels: {} })
})

afterEach(() => page?.unmount())

async function open(getResponse) {
  bankApi.getReconciliation.mockImplementation(getResponse)
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/bank', component: BankReconcile }],
  })
  await router.push('/bank?period=2026-03')
  await router.isReady()
  page = mount(BankReconcile, { global: { plugins: [createPinia(), router, ElementPlus] } })
  await flushPromises()
  return router
}

function runButton() {
  return page.findAll('button').find(button => button.text() === '执行对账')
}

it('separates an imported statement from a generated and confirmed reconciliation', async () => {
  const responses = {
    '2026-03': { exists: false, statement_imported: true },
    '2026-04': { exists: true, statement_imported: true, id: 7, items: [], status: 'confirmed',
      book_balance: 2, statement_balance: 3, adjusted_book: 2, adjusted_statement: 3 },
  }
  const router = await open(async period => responses[period])
  expect(page.text()).toContain('已导入')
  expect(page.text()).not.toContain('调节表摘要')
  expect(runButton().element.disabled).toBe(false)

  await router.push('/bank?period=2026-04')
  await flushPromises()
  expect(page.text()).toContain('调节表摘要')
  expect(page.text()).toContain('公司账面余额（总账银行存款）')
  expect(runButton().element.disabled).toBe(true)
  expect(bankApi.reconcileBank).not.toHaveBeenCalled()
})

it('shows unimported only on a successful empty response, not a read failure', async () => {
  const router = await open(async period => {
    if (period === '2026-04') throw new Error('test request failed')
    return { exists: false, statement_imported: false }
  })
  expect(page.text()).toContain('未导入')
  expect(page.find('[data-testid="reconcile-load-error"]').exists()).toBe(false)
  await router.push('/bank?period=2026-04')
  await flushPromises()
  expect(page.text()).not.toContain('未导入')
  expect(page.find('[data-testid="reconcile-load-error"]').exists()).toBe(true)
  expect(runButton().element.disabled).toBe(true)
})
