import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'

// P1-2 回归：未登录打开 /login 不得发出鉴权请求，也不得在同址反复跳转。

const { route } = vi.hoisted(() => ({ route: { path: '/login', meta: { title: '登录', desc: '' } } }))

vi.mock('vue-router', () => ({
  useRoute: () => route,
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}))

vi.mock('../../src/api/accounts', () => ({
  default: { getAccounts: vi.fn().mockResolvedValue([]) },
}))

vi.mock('../../src/api/intake', () => ({
  default: { listIntakes: vi.fn().mockResolvedValue({ total: 0 }) },
  INTAKE_CHANGED_EVENT: 'intake-changed',
}))

import accountsApi from '../../src/api/accounts'
import intakeApi from '../../src/api/intake'
import { useEnumsStore } from '../../src/stores/enums'
import { redirectToLogin, shouldLoadLayoutData } from '../../src/utils/authPath'

beforeEach(() => {
  setActivePinia(createPinia())
  localStorage.clear()
  vi.clearAllMocks()
})

describe('P1-2 登录页边界', () => {
  it('未登录访问 /login：Layout 不加载账本、枚举、收件箱待办', async () => {
    route.path = '/login'
    const enumsStore = useEnumsStore()
    const fetchEnums = vi.spyOn(enumsStore, 'fetchEnums')

    const Layout = (await import('../../src/components/Layout.vue')).default
    const wrapper = mount(Layout, { shallow: true })
    await flushPromises()

    expect(accountsApi.getAccounts).not.toHaveBeenCalled()
    expect(intakeApi.listIntakes).not.toHaveBeenCalled()
    expect(fetchEnums).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('已登录进入业务页仍会加载账本与枚举（不过度封锁）', async () => {
    localStorage.setItem('auth_access_token', 'tok')
    localStorage.setItem('auth_refresh_token', 'ref')
    localStorage.setItem('auth_expires_at', String(Date.now() + 3600000))
    route.path = '/dashboard'
    const enumsStore = useEnumsStore()
    const fetchEnums = vi.spyOn(enumsStore, 'fetchEnums').mockResolvedValue()

    const Layout = (await import('../../src/components/Layout.vue')).default
    const wrapper = mount(Layout, { shallow: true })
    await flushPromises()

    expect(accountsApi.getAccounts).toHaveBeenCalledTimes(1)
    expect(fetchEnums).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('已在 /login 时 redirectToLogin 不导航（不产生同址重载循环）', () => {
    const navigate = vi.fn()
    expect(redirectToLogin('/login', navigate)).toBe(false)
    expect(navigate).not.toHaveBeenCalled()
  })

  it('非登录页仍正常跳转登录，且登录页即使有残留 token 也不加载数据', () => {
    const navigate = vi.fn()
    expect(redirectToLogin('/', navigate)).toBe(true)
    expect(navigate).toHaveBeenCalledWith('/login')

    expect(shouldLoadLayoutData('/login', true)).toBe(false)
    expect(shouldLoadLayoutData('/products', false)).toBe(false)
    expect(shouldLoadLayoutData('/products', true)).toBe(true)
  })
})
