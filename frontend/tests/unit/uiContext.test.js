import {afterEach,beforeEach,describe,expect,it,vi} from 'vitest'
import {createPinia,setActivePinia} from 'pinia'
import api from '../../src/api'
import {useAccountStore} from '../../src/stores/account'
import {useAuthStore} from '../../src/stores/auth'
vi.mock('../../src/api',()=>({default:{post:vi.fn()}}))
const A={id:11,name:'甲测试',ledger_uid:'a'.repeat(32),lifecycle_revision:1,lifecycle_state:'active',membership_generation:'workspace_admin'}
const B={id:22,name:'乙测试',ledger_uid:'b'.repeat(32),lifecycle_revision:1,lifecycle_state:'active',membership_generation:'workspace_admin'}
let ui,a,auth
beforeEach(async()=>{
  vi.resetModules();vi.useFakeTimers();vi.clearAllMocks();localStorage.clear()
  // 每轮模块重载，同一最新Pinia store。
  setActivePinia(createPinia());a=useAccountStore();auth=useAuthStore()
  a.bindInstance('test-instance');a.setAccounts([A,B]);a.setCurrentAccount(11)
  auth.accessToken='unit-auth';auth.username='fixture-admin';auth.expiresAt=Date.now()+3600000
  api.post.mockResolvedValue({})
  ui=await import('../../src/utils/uiContext')
})
afterEach(()=>vi.useRealTimers())
describe('当前页面提示严格同会话代际',()=>{
  it('未选账和停用不发送，300ms内换账取消旧上下文',async()=>{
    ui.reportUiContext({route:'/sales',title:'甲销售',period:'2026-01'})
    a.setCurrentAccount(22)
    await vi.advanceTimersByTimeAsync(310)
    expect(api.post).not.toHaveBeenCalled()
    ui.reportUiContext({route:'/expenses',title:'乙费用'})
    await vi.advanceTimersByTimeAsync(300)
    expect(api.post).toHaveBeenCalledWith('/ui-context',{account_id:22,route:'/expenses',page_title:'乙费用',period:''},expect.objectContaining({_boundLedgerUid:B.ledger_uid,_boundLedgerRevision:1,_boundAuthSession:auth.sessionRevision}))
    a.setAccounts([A,{...B,lifecycle_state:'disabled',lifecycle_revision:2}])
    ui.reportUiContext({route:'/expenses',title:'停用只读'})
    await vi.advanceTimersByTimeAsync(300)
    expect(api.post).toHaveBeenCalledTimes(1)
    a.setCurrentAccount('');ui.reportUiContext({route:'/reports'});await vi.advanceTimersByTimeAsync(300)
    expect(api.post).toHaveBeenCalledTimes(1)
  })
  it('同名重新登录/同账复启均新上下文，同会话period合并不采用旧路由',async()=>{
    ui.reportUiContext({route:'/reports',title:'报表',period:'2026-01'})
    ui.reportPeriod('2026-02')
    await vi.advanceTimersByTimeAsync(300)
    expect(api.post).toHaveBeenCalledTimes(1);expect(api.post.mock.calls[0][1].period).toBe('2026-02')
    ui.reportUiContext({route:'/reports',title:'报表',period:'2026-02'})
    await vi.advanceTimersByTimeAsync(300);expect(api.post).toHaveBeenCalledTimes(1)
    auth.sessionRevision+=1
    ui.reportPeriod('2026-03')
    await vi.advanceTimersByTimeAsync(300);expect(api.post).toHaveBeenCalledTimes(1)
    ui.reportUiContext({route:'/reports',title:'报表',period:'2026-02'})
    await vi.advanceTimersByTimeAsync(300);expect(api.post).toHaveBeenCalledTimes(2)
    a.setAccounts([{...A,lifecycle_revision:3},B])
    ui.reportUiContext({route:'/reports',title:'报表',period:'2026-02'})
    await vi.advanceTimersByTimeAsync(300);expect(api.post).toHaveBeenCalledTimes(3)
    expect(api.post.mock.calls[2][2]._boundLedgerRevision).toBe(3)
  })
})
