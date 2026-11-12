import { describe, it, expect, vi, beforeEach } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'

vi.mock('../../src/api/index', () => ({
  default: {
    post: vi.fn(),
    get: vi.fn(),
  },
}))

import api from '../../src/api/index'
import { useAuthStore } from '../../src/stores/auth'

// #300：role 随登录响应写入 store 并持久化；菜单显隐（isAdmin）依赖它。
const LOGIN_RESPONSE = {
  access_token: 'tok-300',
  refresh_token: 'ref-300',
  username: 'bigboss',
  account_id: 1,
  role: 'admin',
  expires_in: 7200,
}

describe('auth store 角色字段', () => {
  beforeEach(() => {
    localStorage.clear()
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  it('登录后保存 role 并持久化，isAdmin 只对 admin 为真', async () => {
    api.post.mockResolvedValueOnce(LOGIN_RESPONSE)
    const store = useAuthStore()

    await store.login('bigboss', 'secret-123')

    expect(store.role).toBe('admin')
    expect(store.isAdmin).toBe(true)
    expect(localStorage.getItem('auth_role')).toBe('admin')
  })

  it('普通用户登录 isAdmin 为假', async () => {
    api.post.mockResolvedValueOnce({ ...LOGIN_RESPONSE, role: 'user' })
    const store = useAuthStore()

    await store.login('member', 'secret-123')

    expect(store.role).toBe('user')
    expect(store.isAdmin).toBe(false)
  })

  it('checkSession 从 /auth/me 同步角色（旧会话本地无 role 时补上）', async () => {
    api.post.mockResolvedValueOnce(LOGIN_RESPONSE)
    const store = useAuthStore()
    await store.login('bigboss', 'secret-123')
    store.role = ''

    api.get.mockResolvedValueOnce({ username: 'bigboss', role: 'admin' })
    const ok = await store.checkSession()

    expect(ok).toBe(true)
    expect(store.role).toBe('admin')
    expect(store.isAdmin).toBe(true)
  })

  it('登出清掉 role', async () => {
    api.post.mockResolvedValueOnce(LOGIN_RESPONSE)
    api.post.mockResolvedValueOnce({ message: '已退出登录' })
    const store = useAuthStore()
    await store.login('bigboss', 'secret-123')

    await store.logout()

    expect(store.role).toBe('')
    expect(localStorage.getItem('auth_role')).toBeNull()
  })

  it('注册载荷携带建账必答项 taxpayer_type 与 urban_tax_rate_tier（D1）', async () => {
    api.post.mockResolvedValueOnce(LOGIN_RESPONSE)
    const store = useAuthStore()

    await store.register('bigboss', 'secret-123', 'small_scale', 'city')

    expect(api.post).toHaveBeenCalledWith('/auth/register', {
      username: 'bigboss',
      password: 'secret-123',
      taxpayer_type: 'small_scale',
      urban_tax_rate_tier: 'city',
    })
  })

  it('登录响应带 must_change_password 时写入持久化标记', async () => {
    api.post.mockResolvedValueOnce({ ...LOGIN_RESPONSE, must_change_password: true })
    const store = useAuthStore()

    await store.login('bigboss', 'secret-123')

    expect(store.mustChangePassword).toBe(true)
    expect(localStorage.getItem('auth_must_change_password')).toBe('1')
  })

  it('刷新令牌轮换后保存服务端返回的新 refresh token', async () => {
    api.post.mockResolvedValueOnce(LOGIN_RESPONSE)
    const store = useAuthStore()
    await store.login('bigboss', 'secret-123')

    api.post.mockResolvedValueOnce({
      access_token: 'tok-new',
      refresh_token: 'ref-new',
      expires_in: 7200,
      refresh_expires_in: 604800,
    })
    const ok = await store.refresh()

    expect(ok).toBe(true)
    expect(store.accessToken).toBe('tok-new')
    expect(store.refreshToken).toBe('ref-new')
    expect(localStorage.getItem('auth_refresh_token')).toBe('ref-new')
  })
})
