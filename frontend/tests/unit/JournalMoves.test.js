import { createLedgerPinia } from '../support/ledger-pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import JournalMoves from '../../src/views/JournalMoves.vue'
import ReadFeedback from '../../src/components/ReadFeedback.vue'
import { getJournalMove, getJournalMoves } from '../../src/api/finance'
import { handleError } from '../../src/api/index'

vi.mock('../../src/api/finance', () => ({
  getJournalMoves: vi.fn(),
  getJournalMove: vi.fn(),
}))
vi.mock('../../src/api/index', () => ({
  handleError: vi.fn(),
}))

const stubs = {
  FilterBar: { template: '<div><slot /></div>' },
  'el-card': { template: '<section><slot name="header" /><slot /></section>' },
  'el-date-picker': true,
  'el-select': { template: '<div><slot /></div>' },
  'el-option': true,
  'el-table': { props: ['data'], template: '<div class="table-stub"><slot /></div>' },
  'el-table-column': true,
  'el-pagination': true,
  'el-drawer': {
    props: ['modelValue'],
    emits: ['update:modelValue'],
    template: `<div v-if="modelValue" class="drawer-stub"><slot /><button class="close-drawer" @click="$emit('update:modelValue', false)">关闭</button></div>`,
  },
  'el-empty': true,
  'el-button': true,
}

async function renderMove(moveId) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/finance/books', component: JournalMoves }],
  })
  await router.push({
    path: '/finance/books',
    query: { tab: 'journal', move_id: moveId },
  })
  await router.isReady()
  const wrapper = mount(JournalMoves, {
    global: {
      plugins: [createLedgerPinia(), router],
      stubs,
      directives: { loading: {} },
    },
  })
  await flushPromises()
  return { wrapper, router }
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.removeItem('currentAccountId')
  getJournalMoves.mockResolvedValue({ items: [], total: 0 })
  getJournalMove.mockResolvedValue({ id: 1, lines: [] })
})

describe('凭证深链错误处理', () => {
  it('404 保留原文案并清 move_id，但统一走 handleError', async () => {
    getJournalMove.mockRejectedValue({
      response: { status: 404, data: { detail: '后端 404 文案' } },
    })

    const { wrapper, router } = await renderMove('1')

    expect(getJournalMove).toHaveBeenCalledWith(1)
    expect(handleError).toHaveBeenCalledTimes(1)
    expect(handleError).toHaveBeenCalledWith(
      { response: { status: 404 } },
      { defaultMsg: '凭证不存在或不属于当前账本' },
    )
    expect(router.currentRoute.value.query.move_id).toBeUndefined()
    expect(router.currentRoute.value.query.tab).toBe('journal')
    expect(wrapper.find('.drawer-stub').exists()).toBe(false)
    wrapper.unmount()
  })

  it('无效深链 ID 不请求详情，同样清参数并走统一错误出口', async () => {
    const { wrapper, router } = await renderMove('not-a-number')

    expect(getJournalMove).not.toHaveBeenCalled()
    expect(handleError).toHaveBeenCalledWith(
      { response: { status: 404 } },
      { defaultMsg: '凭证不存在或不属于当前账本' },
    )
    expect(router.currentRoute.value.query.move_id).toBeUndefined()
    expect(router.currentRoute.value.query.tab).toBe('journal')
    wrapper.unmount()
  })

  it('服务暂不可用时不展示上一张，可重试当前凭证；正常关闭后才清参数', async () => {
    getJournalMove.mockResolvedValueOnce({ id: 1, name: '上一次凭证', lines: [] })
    const { wrapper, router } = await renderMove('1')
    expect(wrapper.get('[data-testid="journal-detail-review"]').text()).toContain('上一次凭证')

    getJournalMove.mockRejectedValueOnce({ response: { status: 503, data: { detail: '服务器错误' } } })
    await router.push({ path: '/finance/books', query: { tab: 'journal', move_id: '2' } })
    await flushPromises()

    expect(wrapper.find('.drawer-stub').exists()).toBe(true)
    expect(wrapper.text()).toContain('未展示旧凭证，请重试')
    expect(wrapper.text()).not.toContain('上一次凭证')
    expect(router.currentRoute.value.query.move_id).toBe('2')

    getJournalMove.mockResolvedValueOnce({ id: 2, name: '重试后的凭证', lines: [] })
    wrapper.getComponent(ReadFeedback).vm.$emit('retry')
    await flushPromises()
    expect(getJournalMove).toHaveBeenLastCalledWith(2)
    expect(wrapper.get('[data-testid="journal-detail-review"]').text()).toContain('重试后的凭证')

    await wrapper.get('.close-drawer').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.move_id).toBeUndefined()
    expect(router.currentRoute.value.query.tab).toBe('journal')
    expect(wrapper.find('.drawer-stub').exists()).toBe(false)
    wrapper.unmount()
  })

  it('先读失败、重试才确定凭证不存在时，同样清入口并给统一提示', async () => {
    getJournalMove.mockRejectedValueOnce({ response: { status: 503 } })
    const { wrapper, router } = await renderMove('1')
    expect(wrapper.getComponent(ReadFeedback).exists()).toBe(true)
    getJournalMove.mockRejectedValueOnce({ response: { status: 404 } })
    wrapper.getComponent(ReadFeedback).vm.$emit('retry')
    await flushPromises()

    expect(getJournalMove.mock.calls).toEqual([[1], [1]])
    expect(handleError).toHaveBeenCalledOnce()
    expect(handleError).toHaveBeenCalledWith(
      { response: { status: 404 } },
      { defaultMsg: '凭证不存在或不属于当前账本' },
    )
    expect(wrapper.find('.drawer-stub').exists()).toBe(false)
    expect(router.currentRoute.value.query.move_id).toBeUndefined()
    expect(router.currentRoute.value.query.tab).toBe('journal')
    wrapper.unmount()
  })

  it('详情成功后关闭抽屉会清掉 move_id', async () => {
    const { wrapper, router } = await renderMove('1')

    expect(wrapper.find('.drawer-stub').exists()).toBe(true)
    await wrapper.get('.close-drawer').trigger('click')
    await flushPromises()

    expect(wrapper.find('.drawer-stub').exists()).toBe(false)
    expect(router.currentRoute.value.query.move_id).toBeUndefined()
    expect(router.currentRoute.value.query.tab).toBe('journal')
    wrapper.unmount()
  })
})
