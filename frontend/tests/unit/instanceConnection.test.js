import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import axios from 'axios'
import api, { _resetIdentityCacheForTests } from '../../src/api/index'
import { useAccountStore } from '../../src/stores/account'
import { useAuthStore } from '../../src/stores/auth'

const identity = { protocol_version: 1, instance_id: 'a'.repeat(64), workspace_id: 'b'.repeat(64) }
let requests

beforeEach(() => {
  localStorage.clear()
  setActivePinia(createPinia())
  _resetIdentityCacheForTests()
  requests = []
  const transport = async config => {
    requests.push(config)
    return { status: 200, data: config.url.endsWith('/health')
      ? { status: 'ok', identity } : {}, config, headers: {} }
  }
  axios.defaults.adapter = transport
  api.defaults.adapter = transport
})

describe('软件连接与账本选择', () => {
  it('服务不可达时用中文说明连接失败，阻止业务请求', async () => {
    axios.defaults.adapter = async () => { throw new axios.AxiosError('Network Error') }
    await expect(api.get('/accounts')).rejects.toThrow('无法读取服务身份')
    expect(useAccountStore().connectionError).toContain('请检查服务是否启动')
  })

  it('登录续期及排队重试期间切换账本，两份原表单都必须取消', async () => {
    await api.get('/accounts')
    const store = useAccountStore()
    store.setAccounts([{ id: 11 }, { id: 22 }])
    store.setCurrentAccount(11)
    useAuthStore().refreshToken = 'test-only-refresh'
    let release
    let signalRefresh
    const blocked = new Promise(resolve => { release = resolve })
    const refreshing = new Promise(resolve => { signalRefresh = resolve })
    const attempts = new Map()
    const accepted = []
    api.defaults.adapter = async config => {
      if (config.url === '/auth/refresh') {
        signalRefresh()
        await blocked
        return { status: 200, config, headers: {}, data: { access_token: 'test-only-new-token', expires_in: 7200 } }
      }
      const attempt = attempts.get(config.data) || 0
      attempts.set(config.data, attempt + 1)
      if (!attempt) throw new axios.AxiosError('测试登录过期', 'ERR_BAD_REQUEST', config, null, { status: 401, config, data: {} })
      accepted.push(config)
      return { status: 200, config, headers: {}, data: {} }
    }
    const results = Promise.allSettled([
      api.post('/products', { name: '甲表单一' }),
      api.post('/products', { name: '甲表单二' }),
    ])
    await refreshing
    store.setCurrentAccount(22)
    release()
    const outcomes = await results
    expect(outcomes.map(result => result.status)).toEqual(['rejected', 'rejected'])
    for (const result of outcomes) expect(result.reason.response.data.error.code).toBe('ACCOUNT_CHANGED')
    expect(accepted).toHaveLength(0)
  })

  it('甲账本发起保存后切到乙账本，请求始终绑定甲，不会把甲的内容写到乙', async () => {
    await api.get('/accounts')
    const store = useAccountStore()
    store.setAccounts([{ id: 11 }, { id: 22 }])
    store.setCurrentAccount(11)
    let release
    const blocked = new Promise(resolve => { release = resolve })
    axios.defaults.adapter = async config => {
      if (config.method === 'post') await blocked
      return { status: 200, config, headers: {}, data: { status: 'ok', identity } }
    }
    const saving = api.post('/products', { name: '甲账本商品' })
    await vi.waitFor(() => expect(requests.some(request => request.method === 'post')).toBe(true))
    store.setCurrentAccount(22)
    release()

    // 身份预检缓存窗口内：在途请求按发起时绑定的甲账本身份派发，只会写甲、绝不会写乙
    await expect(saving).resolves.toEqual({})
    const sent = requests.find(request => request.method === 'post')
    expect(sent.headers['X-Account-ID']).toBe('11')

    // 缓存过期后的请求走完整预检：预检期间切账本，原取消语义仍在（发送前拒绝且不出网）
    _resetIdentityCacheForTests()
    requests.length = 0
    let signalStarted
    const started = new Promise(resolve => { signalStarted = resolve })
    const holding = new Promise(resolve => { release = resolve })
    axios.defaults.adapter = async config => {
      signalStarted()
      if (config.url.endsWith('/health')) await holding
      return { status: 200, config, headers: {}, data: { status: 'ok', identity } }
    }
    const saving2 = api.post('/products', { name: '乙账本商品' })
    await started
    store.setCurrentAccount(11)
    release()
    await expect(saving2).rejects.toMatchObject({ response: { data: { error: { code: 'ACCOUNT_CHANGED' } } } })
    expect(requests.filter(request => request.method === 'post')).toHaveLength(0)
  })

  it('相同身份的字段返回顺序变化，不应误报切换实例', async () => {
    await api.get('/accounts')
    useAccountStore().setAccounts([{ id: 11 }])
    useAccountStore().setCurrentAccount(11)
    axios.defaults.adapter = async config => ({ status: 200, config, headers: {}, data: {
      status: 'ok', identity: { workspace_id: identity.workspace_id,
        instance_id: identity.instance_id, protocol_version: 1 },
    } })
    await expect(api.post('/products', { name: '测试商品' })).resolves.toEqual({})
  })

  it('连接切换到另一份服务时，原来选择的账本不能继续写入', async () => {
    await api.get('/accounts')
    useAccountStore().setAccounts([{ id: 11 }])
    useAccountStore().setCurrentAccount(11)
    const newIdentity = { ...identity, instance_id: 'c'.repeat(64) }
    const writes = []
    const transport = async config => {
      if (config.method === 'post') {
        writes.push(config)
        // 模拟后端 InstanceBindingMiddleware：过期身份的写入返回 409 兜底
        const response = { status: 409, config, headers: {}, data: { error: { code: 'INSTANCE_MISMATCH', message: '实例身份不匹配', action: 'none' } } }
        throw new axios.AxiosError('Request failed with status code 409', axios.AxiosError.ERR_BAD_RESPONSE, config, null, response)
      }
      return { status: 200, config, headers: {}, data: { status: 'ok', identity: newIdentity } }
    }
    axios.defaults.adapter = transport
    api.defaults.adapter = transport

    // 缓存窗口内的旧身份写入被后端 409 拒绝（不会写成功）
    await expect(api.post('/products', { name: '测试商品' })).rejects.toMatchObject({ response: { data: { error: { code: 'INSTANCE_MISMATCH' } } } })
    // 409 触发缓存失效：下一请求重新强校验，verifyConnection 发现实例已切换，直接取消请求
    await expect(api.post('/products', { name: '测试商品' })).rejects.toThrow('实例不同')
    // 全程没有任何写入成功送达新实例
    expect(writes).toHaveLength(1)
  })

  it('尚未选择账本时仍可完成登录前的认证请求', async () => {
    await expect(api.post('/auth/login', { username: '测试用户', password: '仅用于测试' })).resolves.toEqual({})
    expect(requests.find(request => request.url === '/auth/login')).toBeTruthy()
  })

  it('核实服务并明确选择账本后，写请求携带实例和账本身份', async () => {
    await api.get('/accounts')
    useAccountStore().setAccounts([{ id: 11 }, { id: 22 }])
    useAccountStore().setCurrentAccount(22)

    await api.post('/products', { name: '测试商品' })

    const write = requests.find(request => request.method === 'post')
    expect(write.headers['X-Account-ID']).toBe('22')
    expect(write.headers['X-Instance-ID']).toBe(identity.instance_id)
  })

  it('存在两个账本但尚未选择时，不能替用户选择第一个写入', async () => {
    useAccountStore().setAccounts([{ id: 11 }, { id: 22 }])

    await expect(api.post('/products', { name: '测试商品' })).rejects.toBeTruthy()
    expect(requests.filter(request => request.method === 'post')).toHaveLength(0)
  })
})
