import { createLedgerScope } from '../../src/utils/ledgerScope'
import { testBinding } from '../support/ledger-pinia'
import { createLedgerPinia } from '../support/ledger-pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { createRouter, createMemoryHistory } from 'vue-router'
import { defineComponent, h } from 'vue'
import IntakeInbox from '../../src/views/IntakeInbox.vue'

vi.mock('../../src/api/intake', () => ({
  default: {
    listIntakes: vi.fn(),
    updateIntakeNotes: vi.fn(),
  },
}))

vi.mock('../../src/api/common', () => ({
  default: { getEnums: vi.fn() },
}))

import intakeApi from '../../src/api/intake'
import commonApi from '../../src/api/common'

function intakeRow(overrides = {}) {
  return {
    id: 7,
    account_id: 1,
    source: 'upload',
    status: 'linked',
    invoice_no: 'NOTE-LINK-0001',
    direction: 'in',
    invoice_type: 'ordinary',
    counterparty_name: '虚构供应商',
    issue_date: '2026-09-20',
    amount_with_tax: '101.00',
    notes: '关联前旧提示',
    invoice_id: 3,
    file_path: null,
    original_filename: '设备发票.pdf',
    extraction: null,
    missing_fields: [],
    ...overrides,
  }
}

// 抽屉内容 IntakeBusiness 的替身：把 :intake 暴露成 data 属性，便于断言打开的是哪一行
const IntakeBusinessStub = defineComponent({
  props: { intake: { type: Object, default: null } },
  setup(props) {
    return () => h('div', { 'data-testid': 'intake-business-stub', 'data-intake-id': String(props.intake?.id ?? '') })
  },
})

async function mountIntake(rows, { query = {}, businessStub = false, pinia = createLedgerPinia() } = {}) {
  intakeApi.listIntakes.mockResolvedValue({ items: rows, total: rows.length })
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/intake', component: IntakeInbox }],
  })
  router.push({ path: '/intake', query })
  await router.isReady()
  const wrapper = mount(IntakeInbox, {
    global: {
      plugins: [pinia, ElementPlus, router],
      stubs: { IntakeBusiness: businessStub ? IntakeBusinessStub : true, IntakeExtraction: true },
    },
  })
  return { wrapper, router }
}

async function mountPage(rows, options) {
  const { wrapper } = await mountIntake(rows, options)
  return wrapper
}

function findButton(wrapper, text) {
  return wrapper.findAll('button').find(button => button.text().includes(text))
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  commonApi.getEnums.mockResolvedValue({ values: {}, labels: {} })
  intakeApi.updateIntakeNotes.mockResolvedValue(intakeRow({ notes: '已更正' }))
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('资料收件更正备注', () => {
  it('已关联收件提交备注和原因后调用更正接口并刷新列表', async () => {
    const wrapper = await mountPage([intakeRow()])
    await flushPromises()

    const entry = wrapper.get('[data-testid="intake-note-btn"]')
    expect(entry.text()).toContain('更正备注')
    expect(entry.attributes('disabled')).toBeUndefined()

    await entry.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('关联前旧提示')

    await wrapper.get('textarea[placeholder="可清空；保存后以此内容为准"]').setValue('已关联设备发票，旧提示作废')
    await wrapper.get('textarea[placeholder="说明为什么更正，例如：关联后旧提示已不适用"]').setValue('关联后旧提示容易误导')
    await findButton(wrapper, '保存更正').trigger('click')
    await flushPromises()

    expect(intakeApi.updateIntakeNotes).toHaveBeenCalledWith(7, {
      notes: '已关联设备发票，旧提示作废',
      reason: '关联后旧提示容易误导',
    }, testBinding)
    expect(intakeApi.listIntakes).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('更正原因为空白时不提交并提示补充原因', async () => {
    const warning = vi.spyOn(ElMessage, 'warning').mockImplementation(() => {})
    const wrapper = await mountPage([intakeRow()])
    await flushPromises()

    await wrapper.get('[data-testid="intake-note-btn"]').trigger('click')
    await flushPromises()
    await wrapper.get('textarea[placeholder="说明为什么更正，例如：关联后旧提示已不适用"]').setValue('   ')
    await findButton(wrapper, '保存更正').trigger('click')
    await flushPromises()

    expect(intakeApi.updateIntakeNotes).not.toHaveBeenCalled()
    expect(warning).toHaveBeenCalledWith('请填写更正原因')
    wrapper.unmount()
  })

  it('已入账收件不提供可用的更正入口', async () => {
    const wrapper = await mountPage([intakeRow({ status: 'posted', invoice_id: 9 })])
    await flushPromises()

    const entry = wrapper.get('[data-testid="intake-note-btn"]')
    expect(entry.attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })
})

describe('收件箱待办直达参数（?intake=）', () => {
  it('route.query.intake 命中时 businessRow 置为对应行、参数被抹掉', async () => {
    const warning = vi.spyOn(ElMessage, 'warning').mockImplementation(() => {})
    const rows = [intakeRow(), intakeRow({ id: 9, invoice_no: 'NOTE-LINK-0002', counterparty_name: '第二份资料' })]
    const { wrapper, router } = await mountIntake(rows, { query: { intake: '9' }, businessStub: true })
    await flushPromises()

    // 列表里有 id=7 和 id=9，命中的必须是 id=9 那行
    expect(wrapper.find('[data-testid="intake-business-stub"]').attributes('data-intake-id')).toBe('9')
    expect(router.currentRoute.value.query.intake).toBeUndefined()
    expect(warning).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('query 指向不存在 id 时出 warning 且参数抹掉', async () => {
    const warning = vi.spyOn(ElMessage, 'warning').mockImplementation(() => {})
    const { wrapper, router } = await mountIntake([intakeRow()], { query: { intake: '999' } })
    await flushPromises()

    expect(warning).toHaveBeenCalledWith('该资料不在当前列表，可能已处理或已删除；请按状态筛选后核对。')
    expect(router.currentRoute.value.query.intake).toBeUndefined()
    wrapper.unmount()
  })
})

describe('收件箱续办（sessionStorage 列表状态）', () => {
  it('同一授权恢复状态和页码，不恢复搜索词', async () => {
    localStorage.setItem('currentAccountId', '1')
    const pinia = createLedgerPinia()
    sessionStorage.setItem('intake-list-state-v2', JSON.stringify({
      scope: createLedgerScope().key(), status: 'linked', keyword: '虚构票号', page: 2, pageSize: 50,
    }))
    const wrapper = await mountPage([intakeRow()], { pinia })
    await flushPromises()

    expect(intakeApi.listIntakes).toHaveBeenCalledWith({ status: 'linked', keyword: undefined, page: 2, page_size: 50 }, testBinding)
    wrapper.unmount()
  })

  it('跨账本丢弃：保存的授权范围 与当前账本不同时用默认筛选与页码', async () => {
    localStorage.setItem('currentAccountId', '1')
    sessionStorage.setItem('intake-list-state-v2', JSON.stringify({
      scope: 'different-ledger', status: 'linked', keyword: '虚构票号', page: 3, pageSize: 50,
    }))
    const wrapper = await mountPage([intakeRow()])
    await flushPromises()

    expect(intakeApi.listIntakes).toHaveBeenCalledWith({ status: undefined, keyword: undefined, page: 1, page_size: 20 }, testBinding)
    wrapper.unmount()
  })

  it('离开页面时把当前筛选与页码连同账本写入 sessionStorage', async () => {
    localStorage.setItem('currentAccountId', '1')
    sessionStorage.removeItem('intake-list-state-v2')
    const wrapper = await mountPage([intakeRow()])
    await flushPromises()

    wrapper.unmount()
    const saved = JSON.parse(sessionStorage.getItem('intake-list-state-v2'))
    expect(saved).toEqual({ scope: createLedgerScope().key(), status: '', page: 1, pageSize: 20 })
    expect(saved).not.toHaveProperty('keyword')
  })

  it('保存的状态损坏时不恢复、按默认加载', async () => {
    localStorage.setItem('currentAccountId', '1')
    sessionStorage.setItem('intake-list-state-v2', '{not-json')
    const wrapper = await mountPage([intakeRow()])
    await flushPromises()

    expect(intakeApi.listIntakes).toHaveBeenCalledWith({ status: undefined, keyword: undefined, page: 1, page_size: 20 }, testBinding)
    wrapper.unmount()
  })
})
