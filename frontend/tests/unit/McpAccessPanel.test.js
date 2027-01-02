import {describe,it,beforeEach,expect,vi} from 'vitest'
import {mount,flushPromises} from '@vue/test-utils'
import {createPinia,setActivePinia} from 'pinia'
import {nextTick} from 'vue'
import {ElMessageBox} from 'element-plus'
import {useAccountStore} from '../../src/stores/account'
import {useAuthStore} from '../../src/stores/auth'
import api from '../../src/api/mcpAccess'
import View from '../../src/components/McpAccessPanel.vue'
import {publicMcpConfigs} from '../../src/utils/mcpPublicConfig'
vi.mock('../../src/api/mcpAccess',()=>({default:{listPairings:vi.fn(),requestPairing:vi.fn(),approvePairing:vi.fn(),revokePairing:vi.fn()}}))
const account={id:11,name:'合成工作账',ledger_uid:'a'.repeat(32),lifecycle_state:'active',lifecycle_revision:1,membership_generation:'workspace_admin'}
const record={pairing_id:'1'.repeat(32),account_id:11,ledger_uid:account.ledger_uid,client_name:'合成Codex',access:'read',status:'pending'}
const launch={command:'C:\\example\\inventory-mcp.exe',env:{INVENTORY_WORKSPACE:'C:\\example\\book',INVENTORY_MCP_PAIRING_ID:record.pairing_id}}
const approved={...record,status:'approved',launch_config:launch}
beforeEach(()=>{localStorage.clear();vi.resetAllMocks();api.listPairings.mockResolvedValue({items:[]})})
async function page(){
  const pinia=createPinia();setActivePinia(pinia)
  const store=useAccountStore();store.bindInstance('fixture-instance');store.setAccounts([account]);store.setCurrentAccount(11)
  const auth=useAuthStore();auth.username='合成用户';auth.accessToken='isolated-unit';auth.expiresAt=Date.now()+3600000
  const w=mount(View,{global:{plugins:[pinia],stubs:{FlowGuidance:true,'el-alert':{props:['title'],template:'<p>{{title}}</p>'},
    'el-button':{props:['disabled'],template:'<button :disabled="disabled"><slot/></button>'},'el-dialog':{props:['modelValue'],template:'<div v-if="modelValue"><slot/><slot name="footer"/></div>'},
    'el-form':true,'el-form-item':true,'el-input':true,'el-checkbox':true,'el-table':true,'el-table-column':true,'el-radio-group':true,'el-radio':true,'el-radio-button':true}}})
  await flushPromises();return {w,store,auth}
}
describe('外部助手明确配对与公开配置',()=>{
 it('只默认只读，生成实际待批准码但没有自动权限，输入短码才批准并读回',async()=>{
  const {w}=await page()
  w.vm.openCreate();w.vm.clientName='合成Codex'
  expect(w.vm.access).toBe('read')
  api.requestPairing.mockResolvedValue({...record,code:'12345678',expires_at:'2026-06-10T12:05:00'})
  api.listPairings.mockResolvedValue({items:[record]})
  await w.vm.startPairing()
  expect(api.requestPairing).toHaveBeenCalledWith({client_name:'合成Codex',access:'read'},expect.objectContaining({_boundLedgerRevision:1}))
  expect(api.approvePairing).not.toHaveBeenCalled()
  expect(w.vm.canApprove).toBe(false)
  expect(w.vm.pending.code).toBe('12345678')
  api.approvePairing.mockResolvedValue(approved);api.listPairings.mockResolvedValue({items:[approved]})
  w.vm.enteredCode='12345678';await nextTick();await w.vm.approve()
  expect(api.approvePairing).toHaveBeenCalledWith(record.pairing_id,'12345678',expect.objectContaining({_boundLedgerRevision:1}))
  expect(w.vm.pending).toBeNull();expect(w.vm.enteredCode).toBe('')
  expect(w.vm.notice).toContain('已批准')
  expect(w.vm.notice).toContain('没有核实可用的本机 MCP 程序路径')
  expect(w.vm.configText).not.toContain('12345678')
  expect(w.vm.configText).not.toContain('isolated-unit')
  expect(w.vm.configText).toBe('')
  w.unmount()
 })
 it('可写必须另确认；切到另一代际后不能发送原次批准',async()=>{
  const {w,store}=await page()
  w.vm.openCreate();w.vm.clientName='合成Codex';w.vm.access='read_write'
  expect(w.vm.canRequest).toBe(false)
  w.vm.writeReviewed=true
  api.requestPairing.mockResolvedValue({...record,access:'read_write',code:'87654321',expires_at:'2026-06-10T12:05:00'})
  api.listPairings.mockResolvedValue({items:[{...record,access:'read_write'}]})
  await w.vm.startPairing()
  w.vm.enteredCode='87654321'
  store.setAccounts([{...account,lifecycle_revision:2}]);await nextTick();await w.vm.approve()
  expect(api.approvePairing).not.toHaveBeenCalled()
  expect(w.vm.pending).toBeNull()
  w.unmount()
 })
 it('停用账本仍可查并撤回本人授权，不能创建其他业务权限',async()=>{
  api.listPairings.mockResolvedValue({items:[approved]});const {w,store}=await page()
  store.setAccounts([{...account,lifecycle_state:'disabled',lifecycle_revision:2}]);await flushPromises()
  expect(w.vm.canCreate).toBe(false)
  const confirmation=vi.spyOn(ElMessageBox,'confirm').mockResolvedValue('confirm')
  api.revokePairing.mockImplementationOnce(async()=>{const revoked={...record,status:'revoked',local_secret_removed:true};api.listPairings.mockResolvedValue({items:[revoked]});return revoked})
  try{
   await w.vm.revoke(w.vm.rows[0])
   expect(api.revokePairing).toHaveBeenCalledWith(record.pairing_id,expect.objectContaining({_boundInstanceId:'fixture-instance'}))
   expect(api.revokePairing.mock.calls[0][1]._boundLedgerUid).toBeUndefined()
   expect(w.vm.notice).toContain('已核实授权撤回')
  }finally{confirmation.mockRestore();w.unmount()}
 })
 it('公开配置不允许带动态命令、Web token、错配ID或待批准状态',()=>{
  expect(publicMcpConfigs(approved)).toBeNull()
  for(const bad of [{...approved,status:'pending'},{...approved,launch_config:{...launch,command:'cmd.exe'}},
      {...approved,launch_config:{...launch,env:{...launch.env,INVENTORY_MCP_ACCESS_TOKEN:'not-allowed'}}},
      {...approved,launch_config:{...launch,env:{...launch.env,INVENTORY_MCP_PAIRING_ID:'2'.repeat(32)}}}]){
    expect(publicMcpConfigs(bad)).toBeNull()
  }
 })
})

const receivedPending={...record,code:'12345678',expires_at:'2026-06-10T12:05:00'}
const without=(row,field)=>Object.fromEntries(Object.entries(row).filter(([key])=>key!==field))
async function begin(w,receipt=receivedPending,listed=[record]){
 w.vm.openCreate();w.vm.clientName=record.client_name
 api.requestPairing.mockResolvedValue(receipt)
 api.listPairings.mockResolvedValue({items:listed})
 await w.vm.startPairing()
}
describe('配对严格读取原次身份',()=>{
 it('实际清单缺任一显示或授权字段、错账或重复编号均无法使用',async()=>{
  const {w}=await page()
  try{
   api.listPairings.mockResolvedValue({items:[record]})
   expect(await w.vm.reload()).toBe(true)
   expect(w.vm.rows).toEqual([record])
   for(const field of ['pairing_id','client_name','account_id','ledger_uid','access','status']){
    api.listPairings.mockResolvedValue({items:[without(record,field)]})
    expect(await w.vm.reload()).toBe(false)
    expect(w.vm.status).toBe('error')
    expect(w.vm.rows).toEqual([])
    expect(w.vm.canCreate).toBe(false)
   }
   for(const items of [[{...record,account_id:99}],[{...record,client_name:''}],[record,{...record,status:'approved'}]]){
    api.listPairings.mockResolvedValue({items})
    expect(await w.vm.reload()).toBe(false)
    expect(w.vm.rows).toEqual([])
   }
   api.listPairings.mockResolvedValue({pairs:[record]})
   expect(await w.vm.reload()).toBe(false)
   expect(api.approvePairing).not.toHaveBeenCalled()
  }finally{w.unmount()}
 })
 it('配对申请缺字段、错误码或不同用户确认事实均不得开启批准',async()=>{
  const {w}=await page()
  try{
   const bad=[...Object.keys(receivedPending).map(field=>without(receivedPending,field)),
    {...receivedPending,client_name:'另一助手'}, {...receivedPending,access:'read_write'},
    {...receivedPending,code:12345678},{...receivedPending,expires_at:'not-a-date'}]
   for(const receipt of bad){
    api.listPairings.mockResolvedValue({items:[]})
    expect(await w.vm.reload()).toBe(true)
    await begin(w,receipt,[])
    expect(w.vm.approveVisible).toBe(false)
    expect(w.vm.pending).toBeNull()
    expect(w.vm.notice).toContain('待核')
    expect(api.approvePairing).not.toHaveBeenCalled()
   }
  }finally{w.unmount()}
 })
 it.each([
  ['不同编号',[{...record,pairing_id:'2'.repeat(32)}]],
  ['同ID不同名称',[{...record,client_name:'另一助手'}]],
  ['过期或非pending',[{...record,status:'expired'}]],
  ['清单空',[]],
 ])('申请回执正确但%s的实际读回不得批准',async(_label,listed)=>{
  const {w}=await page()
  try{
   await begin(w,receivedPending,listed)
   expect(w.vm.pending).toBeNull()
   expect(w.vm.approveVisible).toBe(false)
   w.vm.enteredCode=receivedPending.code;await nextTick();await w.vm.approve()
   expect(api.approvePairing).not.toHaveBeenCalled()
  }finally{w.unmount()}
 })
 it.each([
  ...Object.keys(record).map(field=>['批准缺字段 '+field,without(approved,field),[approved]]),
  ['回执另一有效编号',{...approved,pairing_id:'2'.repeat(32)},[approved]],
  ['回执扩大权限',{...approved,access:'read_write'},[approved]],
  ['回执另一名称',{...approved,client_name:'另一助手'},[approved]],
  ['正确回执但列表换名称',approved,[{...approved,client_name:'另一助手'}]],
  ['正确回执但列表换权限',approved,[{...approved,access:'read_write'}]],
 ])('%s 不得冒充原次已批准',async(_label,receipt,listed)=>{
  const {w}=await page()
  try{
   await begin(w)
   expect(w.vm.pending.pairing_id).toBe(record.pairing_id)
   api.approvePairing.mockResolvedValue(receipt)
   api.listPairings.mockResolvedValue({items:listed})
   w.vm.enteredCode=receivedPending.code;await nextTick();await w.vm.approve()
   expect(api.approvePairing).toHaveBeenCalledTimes(1)
   expect(api.approvePairing).toHaveBeenCalledWith(record.pairing_id,receivedPending.code,expect.anything())
   expect(w.vm.notice).toContain('待核')
   expect(w.vm.noticeType).toBe('warning')
   expect(w.vm.configVisible).toBe(false)
  }finally{w.unmount()}
 })
})
