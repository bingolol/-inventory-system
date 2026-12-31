import { createLedgerPinia } from '../support/ledger-pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { createRouter, createMemoryHistory } from 'vue-router'
import { defineComponent, h } from 'vue'
import SupplyChain from '../../src/views/SupplyChain.vue'
import OrderListView from '../../src/components/OrderListView.vue'

vi.mock('../../src/api/common', () => ({
  default: { getEnums: vi.fn() },
}))

import commonApi from '../../src/api/common'

// 透传目标的替身：把收到的 focusOrderId 暴露成 data 属性，便于断言
const OrderListViewCapture = defineComponent({
  props: { focusOrderId: { type: Number, default: null } },
  setup(props) {
    return () => h('div', { 'data-testid': 'order-list-stub', 'data-focus-order-id': String(props.focusOrderId ?? '') })
  },
})

function orderRow(overrides = {}) {
  return {
    id: 1,
    order_no: 'PO-2510-0001',
    supplier_id: 3,
    supplier_name: '虚构供应商',
    items: [],
    total_price: '103.00',
    has_invoice: true,
    source_type: 'invoice',
    payment_method: 'company',
    payment_status: 'unpaid',
    status: 'pending',
    business_date: '2025-10-20',
    notes: '',
    ...overrides,
  }
}

async function mountWithRoute(component, { query = {}, stubs = {}, props = {}, routePath = '/todo-locate' } = {}) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: routePath, component }],
  })
  router.push({ path: routePath, query })
  await router.isReady()
  return mount(component, {
    props,
    global: {
      plugins: [createLedgerPinia(), ElementPlus, router],
      stubs,
    },
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  commonApi.getEnums.mockResolvedValue({ values: {}, labels: {} })
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('供应链待办 tab 切换（?tab=）', () => {
  it('tab=purchases&order=42 时激活采购页签并把 order 透传给采购列表', async () => {
    const wrapper = await mountWithRoute(SupplyChain, {
      query: { tab: 'purchases', order: '42' },
      routePath: '/supply-chain',
      stubs: {
        OrderListView: OrderListViewCapture,
        InventorySection: true,
        PartnerList: true,
        ProductsPage: true,
      },
    })
    await flushPromises()

    expect(wrapper.find('.el-tabs__item.is-active').text()).toContain('采购')
    const stub = wrapper.find('[data-testid="order-list-stub"]')
    expect(stub.exists()).toBe(true)
    expect(stub.attributes('data-focus-order-id')).toBe('42')
    wrapper.unmount()
  })

  it('tab=suppliers 激活供应商页签', async () => {
    const wrapper = await mountWithRoute(SupplyChain, {
      query: { tab: 'suppliers' },
      routePath: '/supply-chain',
      stubs: {
        OrderListView: true,
        InventorySection: true,
        PartnerList: true,
        ProductsPage: true,
      },
    })
    await flushPromises()

    expect(wrapper.find('.el-tabs__item.is-active').text()).toContain('供应商')
    wrapper.unmount()
  })
})

describe('采购单待办定位（?order=，OrderListView 内定位）', () => {
  function mountOrderList(focusOrderId) {
    const getList = vi.fn().mockResolvedValue({
      items: [
        orderRow({ id: 41, order_no: 'PO-2510-0041' }),
        orderRow({ id: 42, order_no: 'PO-2510-0042' }),
      ],
      total: 2,
      summary: { total_price: '206.00' },
    })
    const api = {
      getList,
      update: vi.fn(),
      delete: vi.fn(),
      confirmSuspension: vi.fn(),
    }
    const wrapper = mount(OrderListView, {
      props: {
        title: '采购记录',
        orderType: 'purchase',
        api,
        focusOrderId,
      },
      global: {
        plugins: [createLedgerPinia(), ElementPlus],
        stubs: { OrderFormDialog: true, NoInvoiceOrderDialog: true },
      },
    })
    return { wrapper, api }
  }

  it('order 命中当前列表时该行加 row-focus 高亮', async () => {
    const { wrapper, api } = mountOrderList(42)
    await flushPromises()

    expect(api.getList).toHaveBeenCalled()
    const focusRows = wrapper.findAll('tr').filter(tr => tr.classes().includes('row-focus'))
    expect(focusRows).toHaveLength(1)
    // 单号经 splitOrderNo 拆两行渲染（PO / 2510-0042），文本里没有连字符
    expect(focusRows[0].text()).toContain('2510-0042')
    expect(focusRows[0].text()).not.toContain('2510-0041')
    wrapper.unmount()
  })

  it('order 不在当前列表（已删/不在当页）时出 warning，不静默', async () => {
    const warning = vi.spyOn(ElMessage, 'warning').mockImplementation(() => {})
    const { wrapper } = mountOrderList(999)
    await flushPromises()

    expect(warning).toHaveBeenCalledWith(expect.stringContaining('#999'))
    expect(wrapper.findAll('.row-focus')).toHaveLength(0)
    wrapper.unmount()
  })

  it('翻页/重查后不重复定位警告（定位按参数值只消费一次）', async () => {
    const warning = vi.spyOn(ElMessage, 'warning').mockImplementation(() => {})
    const { wrapper } = mountOrderList(999)
    await flushPromises()
    expect(warning).toHaveBeenCalledTimes(1)

    // 走页面自身的查询入口触发同一参数值下的列表刷新，不再触发定位警告
    await wrapper.get('[data-testid="filter-search"]').trigger('click')
    await flushPromises()

    expect(warning).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })
})
