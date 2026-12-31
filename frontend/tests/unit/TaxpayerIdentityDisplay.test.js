import { createLedgerPinia, setTestAccounts } from '../support/ledger-pinia'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia } from 'pinia'

// #334 回归：纳税人身份显示三态化——unverified（列值缺失/非申报身份值）必须显示
// 「身份待核实」，不得折叠成「小规模纳税人」等具体身份（未知不折算成具体值）。

import { taxpayerIdentityLabel } from '../../src/utils/taxpayerIdentity'
import { useAccountStore } from '../../src/stores/account'
import Layout from '../../src/components/Layout.vue'

const { route, getAccountsMock } = vi.hoisted(() => ({
  route: { path: '/dashboard', meta: { title: '', desc: '' } },
  getAccountsMock: vi.fn(),
}))

vi.mock('vue-router', () => ({
  useRoute: () => route,
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}))

vi.mock('../../src/api/accounts', () => ({
  default: {
    getAccounts: getAccountsMock,
    updateAccount: vi.fn(),
    createAccount: vi.fn(),
    deleteAccount: vi.fn(),
    getTaxpayerIdentities: vi.fn().mockResolvedValue([]),
  },
}))

vi.mock('../../src/api/intake', () => ({
  default: { listIntakes: vi.fn().mockResolvedValue({ total: 0 }) },
  INTAKE_CHANGED_EVENT: 'intake-changed',
}))

vi.mock('../../src/stores/enums', () => ({
  useEnumsStore: () => ({
    fetchEnums: vi.fn().mockResolvedValue(),
    accountKindOptions: [],
    incomeTaxMethodOptions: [],
    vatFilingCycleOptions: [],
  }),
}))

const elStubs = {
  'el-descriptions': { template: '<div><slot /></div>' },
  'el-descriptions-item': {
    props: ['label'],
    template: '<div class="desc-item">{{ label }}：<slot /></div>',
  },
  'el-button': { template: '<button type="button"><slot /></button>' },
  'el-select': { template: '<div><slot /></div>' },
  'el-option': { template: '<div />' },
}

describe('taxpayerIdentityLabel 三态映射', () => {
  it('general / small_scale 显示具体身份', () => {
    expect(taxpayerIdentityLabel('general')).toBe('一般纳税人')
    expect(taxpayerIdentityLabel('small_scale')).toBe('小规模纳税人')
  })

  it('列值缺失或未加载显示身份待核实，不折叠成默认身份', () => {
    expect(taxpayerIdentityLabel(undefined)).toBe('身份待核实')
    expect(taxpayerIdentityLabel(null)).toBe('身份待核实')
    expect(taxpayerIdentityLabel('')).toBe('身份待核实')
  })

  it('small_micro 是所得税优惠资格不是申报身份，显示身份待核实', () => {
    expect(taxpayerIdentityLabel('small_micro')).toBe('身份待核实')
    expect(taxpayerIdentityLabel('unknown_value')).toBe('身份待核实')
  })
})

describe('AccountSettingsPanel 纳税人身份三态', () => {
  beforeEach(() => {
    setActivePinia(createLedgerPinia())
    localStorage.clear()
  })

  async function mountPanel(taxpayerType) {
    const store = useAccountStore()
    const account = { id: 1, name: '测试账本', type: 'company' }
    if (taxpayerType !== undefined) account.taxpayer_type = taxpayerType
    setTestAccounts(store, [account])
    store.setCurrentAccount(1)
    const AccountSettingsPanel = (await import('../../src/components/AccountSettingsPanel.vue')).default
    const wrapper = mount(AccountSettingsPanel, { global: { stubs: elStubs } })
    await flushPromises()
    return wrapper
  }

  const identityText = wrapper =>
    wrapper.findAll('.desc-item').map(item => item.text()).find(text => text.startsWith('纳税人身份')) || ''

  it('一般纳税人账本显示一般纳税人', async () => {
    const wrapper = await mountPanel('general')
    expect(identityText(wrapper)).toContain('一般纳税人')
    expect(identityText(wrapper)).not.toContain('小规模纳税人')
    expect(identityText(wrapper)).not.toContain('身份待核实')
  })

  it('小规模纳税人账本显示小规模纳税人', async () => {
    const wrapper = await mountPanel('small_scale')
    expect(identityText(wrapper)).toContain('小规模纳税人')
    expect(identityText(wrapper)).not.toContain('一般纳税人')
    expect(identityText(wrapper)).not.toContain('身份待核实')
  })

  it('列值缺失显示身份待核实，不出现默认身份', async () => {
    const wrapper = await mountPanel(undefined)
    expect(identityText(wrapper)).toContain('身份待核实')
    expect(identityText(wrapper)).not.toContain('一般纳税人')
    expect(identityText(wrapper)).not.toContain('小规模纳税人')
  })

  it('优惠资格值 small_micro 不当申报身份显示', async () => {
    const wrapper = await mountPanel('small_micro')
    expect(identityText(wrapper)).toContain('身份待核实')
    expect(identityText(wrapper)).not.toContain('小规模纳税人')
  })
})

describe('Layout 侧栏身份三态', () => {
  beforeEach(() => {
    setActivePinia(createLedgerPinia())
    localStorage.clear()
    localStorage.setItem('auth_access_token', 'tok')
    localStorage.setItem('auth_refresh_token', 'ref')
    localStorage.setItem('auth_expires_at', String(Date.now() + 3600000))
  })

  async function mountLayout({ type = 'company', taxpayerType } = {}) {
    const store = useAccountStore()
    const account = { id: 1, name: '测试账本', type }
    if (taxpayerType !== undefined) account.taxpayer_type = taxpayerType
    // Layout onMounted 会用 getAccounts 的返回覆盖 store；mock 返回同一账本避免被清空
    setTestAccounts(store, [account])
    getAccountsMock.mockResolvedValue([...store.accounts])
    store.setCurrentAccount(1)
    const wrapper = mount(Layout, { shallow: true, global: { stubs: elStubs } })
    await flushPromises()
    return wrapper
  }

  const sideTypeText = wrapper =>
    wrapper.findAll('.side-type').map(item => item.text()).join('|')

  it('一般纳税人账本显示一般纳税人', async () => {
    const wrapper = await mountLayout({ taxpayerType: 'general' })
    expect(sideTypeText(wrapper)).toContain('一般纳税人')
    expect(sideTypeText(wrapper)).not.toContain('身份待核实')
  })

  it('小规模纳税人账本显示小规模纳税人', async () => {
    const wrapper = await mountLayout({ taxpayerType: 'small_scale' })
    expect(sideTypeText(wrapper)).toContain('小规模纳税人')
    expect(sideTypeText(wrapper)).not.toContain('身份待核实')
  })

  it('列值缺失显示身份待核实，不出现默认身份', async () => {
    const wrapper = await mountLayout({})
    expect(sideTypeText(wrapper)).toContain('身份待核实')
    expect(sideTypeText(wrapper)).not.toContain('一般纳税人')
    expect(sideTypeText(wrapper)).not.toContain('小规模纳税人')
  })

  it('个人账本不显示申报身份标签', async () => {
    const wrapper = await mountLayout({ type: 'personal', taxpayerType: 'small_scale' })
    expect(sideTypeText(wrapper)).toBe('')
  })
})
