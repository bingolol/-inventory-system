import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import JournalMoves from '../../src/views/JournalMoves.vue'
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
      plugins: [createPinia(), router],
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

  it('非 404 保留既有统一错误处理，关闭抽屉后按原逻辑清参数', async () => {
    const error = { response: { status: 500, data: { detail: '服务器错误' } } }
    getJournalMove.mockRejectedValue(error)

    const { wrapper, router } = await renderMove('1')

    expect(handleError).toHaveBeenCalledWith(error, {
      defaultMsg: '加载凭证详情失败，请检查凭证是否存在',
    })
    expect(router.currentRoute.value.query.move_id).toBeUndefined()
    expect(router.currentRoute.value.query.tab).toBe('journal')
    expect(wrapper.find('.drawer-stub').exists()).toBe(false)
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
