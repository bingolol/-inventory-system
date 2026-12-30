import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import axios from 'axios'
import api, { _resetIdentityCacheForTests } from '../../src/api/index'
import { useAccountStore } from '../../src/stores/account'
import { useAuthStore } from '../../src/stores/auth'
import { isResultUnknown } from '../../src/utils/errorHandler'

const identity = { protocol_version: 1, instance_id: 'a'.repeat(64), workspace_id: 'b'.repeat(64) }
const ledgerA = { id: 11, name: '原采购账', ledger_uid: 'a'.repeat(32), lifecycle_state:'active', lifecycle_revision:1,membership_generation:'workspace_admin' }
const ledgerB = { id: 22, name: '新销售账', ledger_uid: 'b'.repeat(32), lifecycle_state:'active', lifecycle_revision:1,membership_generation:'workspace_admin' }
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
    store.setAccounts([ledgerA, ledgerB])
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
    store.setAccounts([ledgerA, ledgerB])
    store.setCurrentAccount(11)
    let release, began
    const blocked = new Promise(resolve => { release = resolve })
    const dispatched = new Promise(resolve => { began = resolve })
    api.defaults.adapter = async config => {
      requests.push(config)
      if (config.method === 'post') {
        began()
        await blocked
      }
      return { status: 200, config, headers: {}, data: {} }
    }
    const saving = api.post('/products', { name: '甲账本商品' })
    await dispatched
    store.setCurrentAccount(22)
    release()

    // 身份预检缓存窗口内：在途请求按发起时绑定的甲账本身份派发，只会写甲、绝不会写乙
    await expect(saving).rejects.toMatchObject({ code: 'LEDGER_RESULT_REQUIRES_REVIEW' })
    expect(isResultUnknown(await saving.catch(error => error))).toBe(true)
    expect(store.originalLedgerNotice.message).toMatch(/原采购账.*核对.*不要重复提交/)
    expect(store.currentLedgerUid).toBe(ledgerB.ledger_uid)
    const sent = requests.find(request => request.method === 'post')
    expect(sent.headers['X-Account-ID']).toBe('11')
    expect(sent.headers['X-Ledger-UID']).toBe(ledgerA.ledger_uid)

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

  it('切走再切回同一账本后仍不交付上个页面的迟到读取', async () => {
    await api.get('/accounts')
    const store = useAccountStore()
    store.setAccounts([ledgerA, ledgerB])
    store.setCurrentAccount(11)
    let release, started
    const begun = new Promise(resolve => { started = resolve })
    const blocked = new Promise(resolve => { release = resolve })
    api.defaults.adapter = async config => {
      started()
      await blocked
      return { status: 200, config, headers: {}, data: { id: '旧结果' } }
    }
    const pending = api.get('/products')
    await begun
    store.setCurrentAccount(22)
    store.setCurrentAccount(11)
    release()
    await expect(pending).rejects.toMatchObject({ code: 'ERR_CANCELED' })
    expect(store.originalLedgerNotice).toBeNull()
  })

  it('前一个登录会话的批准响应不更新确认框或向新登录用户展示旧账名', async () => {
    await api.get('/accounts')
    const store = useAccountStore()
    store.setAccounts([ledgerA])
    store.setCurrentAccount(11)
    window.__confirmDialogPoll = vi.fn()
    let release, started
    const begun = new Promise(resolve => { started = resolve })
    const blocked = new Promise(resolve => { release = resolve })
    api.defaults.adapter = async config => {
      started()
      await blocked
      return { status: 202, config, headers: {}, data: { confirm_token: 'fake-card' } }
    }
    try {
      const pending = api.post('/products', { name: '旧会话待确认' })
      await begun
      useAuthStore().clearSession()
      release()
      await expect(pending).rejects.toMatchObject({ code: 'LEDGER_RESULT_REQUIRES_REVIEW' })
      expect(window.__confirmDialogPoll).not.toHaveBeenCalled()
      expect(store.originalLedgerNotice).toBeNull()
    } finally {
      delete window.__confirmDialogPoll
    }
  })

  it('同名重新登录不能继承旧表单认证，正常同次登录仍可保存', async () => {
    await api.get('/accounts')
    const store = useAccountStore()
    const auth = useAuthStore()
    store.setAccounts([ledgerA])
    store.setCurrentAccount(11)
    auth._applyLoginData({ username: '同名账号', access_token: 'old-test-token', refresh_token: 'old-test-refresh' })
    const frozen = auth.sessionRevision
    auth.clearSession()
    auth._applyLoginData({ username: '同名账号', access_token: 'new-test-token', refresh_token: 'new-test-refresh' })

    await expect(api.post('/products', { name: '旧表单' }, { _boundAuthSession: frozen }))
      .rejects.toMatchObject({ response: { data: { error: { code: 'AUTH_SESSION_CHANGED' } } } })
    expect(requests.filter(config => config.url === '/products')).toHaveLength(0)
    await expect(api.post('/products', { name: '新表单' }, { _boundAuthSession: auth.sessionRevision })).resolves.toEqual({})
    expect(requests.find(config => config.url === '/products').headers.Authorization).toBe('Bearer new-test-token')
  })

  it('别的标签页改写共享令牌不会替本窗口的已有表单 换登录凭据', async () => {
    await api.get('/accounts')
    const store = useAccountStore()
    const auth = useAuthStore()
    store.setAccounts([ledgerA])
    store.setCurrentAccount(11)
    auth._applyLoginData({ username: '窗口甲', access_token: 'tab-a-token', refresh_token: 'tab-a-refresh' })
    localStorage.setItem('auth_access_token', 'tab-b-token')
    await expect(api.post('/products', { name: '窗口甲表单' }, { _boundAuthSession: auth.sessionRevision })).resolves.toEqual({})
    expect(requests.find(config => config.url === '/products').headers.Authorization).toBe('Bearer tab-a-token')
  })

  it('相同身份的字段返回顺序变化，不应误报切换实例', async () => {
    await api.get('/accounts')
    useAccountStore().setAccounts([ledgerA])
    useAccountStore().setCurrentAccount(11)
    axios.defaults.adapter = async config => ({ status: 200, config, headers: {}, data: {
      status: 'ok', identity: { workspace_id: identity.workspace_id,
        instance_id: identity.instance_id, protocol_version: 1 },
    } })
    await expect(api.post('/products', { name: '测试商品' })).resolves.toEqual({})
  })

  it('连接切换到另一份服务时，原来选择的账本不能继续写入', async () => {
    await api.get('/accounts')
    useAccountStore().setAccounts([ledgerA])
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

    // 缓存窗口内的旧身份写入被后端 409 拒绝（不会写成功）——这是真正的防护
    await expect(api.post('/products', { name: '测试商品' })).rejects.toMatchObject({ response: { data: { error: { code: 'INSTANCE_MISMATCH' } } } })
    // 409 触发缓存失效：下一请求重新核对身份后自动接上新服务，
    // 不再把「换了实例」当成不可恢复的错误把用户挡在外面（#403）
    await expect(api.get('/accounts')).resolves.toBeTruthy()
    // 只有第一次写入尝试出网，且被后端拒绝
    expect(writes).toHaveLength(1)
  })

  it('浏览器里存着旧实例身份时自动更新，不拦请求', async () => {
    localStorage.setItem('inventory_connection_identity', JSON.stringify({
      protocol_version: 1, instance_id: 'deadbeef'.repeat(8), workspace_id: 'deadbeef'.repeat(8),
    }))
    // 换装/换目录后旧记录过期，但数据没变：应自动接上，不该让用户重连
    await expect(api.get('/accounts')).resolves.toBeTruthy()
    const stored = JSON.parse(localStorage.getItem('inventory_connection_identity'))
    expect(stored.instance_id).toBe(identity.instance_id)
  })

  it('启动器在地址栏点名的实例对不上时仍然拒绝', async () => {
    // 地址栏 ?instance_id= 是启动器的明确指定：服务不是它，说明连错服务，必须停
    const original = window.location.search
    delete window.location
    window.location = { search: `?instance_id=${'f'.repeat(64)}`, pathname: '/' }
    try {
      await expect(api.get('/accounts')).rejects.toThrow('启动器指定的实例不同')
    } finally {
      window.location = { search: original, pathname: '/' }
    }
  })

  it('尚未选择账本时仍可完成登录前的认证请求', async () => {
    await expect(api.post('/auth/login', { username: '测试用户', password: '仅用于测试' })).resolves.toEqual({})
    expect(requests.find(request => request.url === '/auth/login')).toBeTruthy()
  })

  it('核实服务并明确选择账本后，写请求携带实例和账本身份', async () => {
    await api.get('/accounts')
    useAccountStore().setAccounts([ledgerA, ledgerB])
    useAccountStore().setCurrentAccount(22)

    await api.post('/products', { name: '测试商品' })

    const write = requests.find(request => request.method === 'post')
    expect(write.headers['X-Account-ID']).toBe('22')
    expect(write.headers['X-Ledger-UID']).toBe(ledgerB.ledger_uid)
    expect(write.headers['X-Instance-ID']).toBe(identity.instance_id)
  })

  it('同一个数字账本号出现新的代际时不承接旧选择或旧请求', async () => {
    await api.get('/accounts')
    const store = useAccountStore()
    store.setAccounts([ledgerA])
    store.setCurrentAccount(ledgerA.id)
    const replacement = { ...ledgerA, ledger_uid: ledgerB.ledger_uid }
    store.setAccounts([replacement])
    expect(store.currentAccountId).toBe('')
    expect(store.currentLedgerUid).toBe('')

    store.setCurrentAccount(replacement.id)
    await expect(api.post('/products', { name: '旧表单' }, {
      _boundAccountId: String(ledgerA.id), _boundLedgerUid: ledgerA.ledger_uid
    })).rejects.toMatchObject({ response: { data: { error: { code: 'ACCOUNT_CHANGED' } } } })
    expect(requests.filter(request => request.method === 'post')).toHaveLength(0)
    await expect(api.post('/products', { name: '重新选择后的新表单' })).resolves.toEqual({})
    expect(requests.find(request => request.method === 'post').headers['X-Ledger-UID']).toBe(replacement.ledger_uid)
  })

  it('升级前只记得数字的本地旧选择不自动变成确认', async () => {
    localStorage.setItem('currentAccountId', String(ledgerA.id))
    localStorage.setItem('currentAccountInstanceId', identity.instance_id)
    const store = useAccountStore()
    store.setAccounts([ledgerA])
    expect(store.currentAccountId).toBe('')
    await expect(api.post('/products', { name: '旧表单' })).rejects.toMatchObject({
      response: { data: { error: { code: 'NO_ACCOUNT' } } }
    })
    expect(requests.filter(request => request.method === 'post')).toHaveLength(0)
  })

  it('存在两个账本但尚未选择时，不能替用户选择第一个写入', async () => {
    useAccountStore().setAccounts([ledgerA, ledgerB])

    await expect(api.post('/products', { name: '测试商品' })).rejects.toBeTruthy()
    expect(requests.filter(request => request.method === 'post')).toHaveLength(0)
  })
})

describe('无票单原次请求的身份绑定', () => {
  it('页面准备后服务实例切换，不实际发送旧无票单', async () => {
    await api.get('/accounts')
    useAuthStore().username = '同一个用户'
    useAccountStore().setCurrentAccount(11)
    _resetIdentityCacheForTests()
    axios.defaults.adapter = async config => ({
      status: 200, config, headers: {},
      data: { status: 'ok', identity: { ...identity, instance_id: 'c'.repeat(64) } },
    })
    await expect(api.post('/sales/no-invoice', { idempotency_key: 'old-key' }, {
      _boundInstanceId: identity.instance_id, _boundAccountId: '11', _boundNoInvoiceUsername: '同一个用户',
    })).rejects.toThrow('原请求所属实例已切换')
    expect(requests.some(r => r.url === '/sales/no-invoice')).toBe(false)
  })

  it('登录人变化且仍能操作同一账本，不实际发送旧无票单', async () => {
    await api.get('/accounts')
    useAuthStore().username = '另一位用户'
    useAccountStore().setCurrentAccount(11)
    await expect(api.post('/purchases/no-invoice', { idempotency_key: 'old-key' }, {
      _boundInstanceId: identity.instance_id, _boundAccountId: '11', _boundNoInvoiceUsername: '原登录人',
    })).rejects.toThrow('原请求所属登入账号已切换')
    expect(requests.some(r => r.url === '/purchases/no-invoice')).toBe(false)
  })
})

describe('账本生命周期实际授权代际', () => {
  it('停用和重新启用不承接旧表单代际；新表单发送实际新revision', async () => {
    await api.get('/accounts')
    const store = useAccountStore()
    store.setAccounts([ledgerA])
    store.setCurrentAccount(11)
    const old = {_boundAccountId:'11',_boundLedgerUid:ledgerA.ledger_uid,_boundLedgerRevision:1}
    store.setAccounts([{...ledgerA,lifecycle_state:'disabled',lifecycle_revision:2}])
    expect(store.currentLedgerWritable).toBe(false)
    await api.get('/products')
    expect(requests.at(-1).headers['X-Ledger-Revision']).toBe('2')
    await expect(api.post('/products',{name:'旧表单'},old)).rejects.toBeTruthy()
    await expect(api.post('/products',{name:'停用时新写入'})).rejects.toBeTruthy()
    expect(requests.filter(r=>r.method==='post')).toHaveLength(0)
    await api.post('/accounts/11/lifecycle',{state:'active',reason:'明确重新启用',confirm_reenable:true})
    expect(requests.at(-1).headers['X-Ledger-Revision']).toBe('2')
    store.setAccounts([{...ledgerA,lifecycle_state:'active',lifecycle_revision:3}])
    await expect(api.post('/products',{name:'复启仍不能使用旧表单'},old)).rejects.toBeTruthy()
    await api.post('/products',{name:'明确新操作'})
    expect(requests.at(-1).headers['X-Ledger-Revision']).toBe('3')
    expect(requests.filter(r=>r.url==='/products'&&r.method==='post')).toHaveLength(1)
  })
  it('未核实状态仍可读取但禁止写入，备份全局接口不伪造账套头', async()=>{
    await api.get('/accounts')
    const store=useAccountStore()
    store.setAccounts([{id:11,name:'旧状态未知',ledger_uid:ledgerA.ledger_uid,membership_generation:'workspace_admin'}])
    store.setCurrentAccount(11)
    await api.get('/products')
    expect(requests.at(-1).headers['X-Ledger-Revision']).toBeUndefined()
    await expect(api.post('/products',{name:'不可靠的旧状态'})).rejects.toBeTruthy()
    expect(requests.filter(r=>r.url==='/products'&&r.method==='post')).toHaveLength(0)
    await api.get('/backup/list')
    expect(requests.at(-1).headers['X-Ledger-UID']).toBeUndefined()
    expect(requests.at(-1).headers['X-Ledger-Revision']).toBeUndefined()
  })
  it('服务端拒绝旧代际，仅标待核并提示刷新，不重放实际写入',async()=>{
    await api.get('/accounts')
    const store=useAccountStore()
    store.setAccounts([ledgerA]);store.setCurrentAccount(11)
    const refresh=vi.fn();window.addEventListener('ledger-authority-refresh',refresh)
    api.defaults.adapter=async config=>{
      requests.push(config)
      throw new axios.AxiosError('旧状态', 'ERR_BAD_REQUEST', config,null,{status:409,config,data:{error:{code:'LEDGER_IDENTITY_MISMATCH',message:'没有执行，代际失配',action:'none'}}})
    }
    try{
      await expect(api.post('/products',{name:'只发送一次'})).rejects.toBeTruthy()
      expect(requests.filter(r=>r.url==='/products'&&r.method==='post')).toHaveLength(1)
      expect(store.currentLedgerWritable).toBe(false)
      expect(refresh).toHaveBeenCalledTimes(1)
    }finally{window.removeEventListener('ledger-authority-refresh',refresh)}
  })
})

  it('撤回本人MCP授权是工作区级唯一安全删除例外，仍带真实实例，停用普通写不被放开',async()=>{
    await api.get('/accounts')
    const store=useAccountStore()
    store.setAccounts([{...ledgerA,lifecycle_state:'disabled',lifecycle_revision:2}]);store.setCurrentAccount(11)
    await api.delete('/mcp-access/'+'1'.repeat(32))
    const revoked=requests.at(-1)
    expect(revoked.headers['X-Instance-ID']).toBe(identity.instance_id)
    expect(revoked.headers['X-Ledger-UID']).toBeUndefined()
    expect(revoked.headers['X-Ledger-Revision']).toBeUndefined()
    await expect(api.post('/mcp-access',{client_name:'不得在停用时新建',access:'read'})).rejects.toBeTruthy()
    await expect(api.delete('/products/12')).rejects.toBeTruthy()
    expect(requests.filter(r=>r.method==='post'||r.url==='/products/12')).toHaveLength(0)
  })

it('同UID和生命周期下撤成员再授予必须新成员代际，旧绑定读写均不发送',async()=>{
  await api.get('/accounts')
  const store=useAccountStore(),old='1'.repeat(32),fresh='2'.repeat(32)
  store.setAccounts([{...ledgerA,membership_generation:old}]);store.setCurrentAccount(11)
  await api.get('/products')
  expect(requests.at(-1).headers['X-Ledger-Grant']).toBe(old)
  const previous=store.selectionRevision
  const bound={_boundAccountId:'11',_boundLedgerUid:ledgerA.ledger_uid,_boundLedgerRevision:1,_boundLedgerGrant:old}
  store.setAccounts([{...ledgerA,membership_generation:fresh,membership_header_required:true}])
  expect(store.selectionRevision).toBeGreaterThan(previous)
  await expect(api.get('/products',bound)).rejects.toBeTruthy()
  await expect(api.post('/products',{name:'旧草案'},bound)).rejects.toBeTruthy()
  expect(requests.filter(r=>r.url==='/products')).toHaveLength(1)
  await api.post('/products',{name:'重新明确新操作'})
  expect(requests.at(-1).headers['X-Ledger-Grant']).toBe(fresh)
})
