<template>
  <section class="pairing-panel" data-testid="mcp-access-panel">
    <FlowGuidance title="在本机为外部 AI 助手单独授权" check>
      配对只授权当前明确选中的账本，不是交出登录密码。只读是默认；允许写入仍受实际原单、期间与逐项确认门禁。撤回后现有助手也失去授权。
    </FlowGuidance>
    <p>当前账本：{{ accountStore.currentAccount.name || '尚未选择' }}。本机连接只适用于启动此桌面应用的同一个 Windows 用户；换电脑或恢复旧备份须重新配对。</p>
    <el-alert v-if="status!=='ready'" :title="status==='loading'?'正在核实已授权的助手':'授权清单尚未核实，不能视为没有授权。'" type="warning" :closable="false" />
    <el-alert v-if="notice" :title="notice" :type="noticeType" :closable="false" show-icon />
    <el-button size="small" :disabled="busy" @click="reload">重新读取授权</el-button>
    <el-button type="primary" size="small" data-testid="mcp-pair-start" :disabled="!canCreate" @click="openCreate">连接新助手</el-button>
    <el-table v-if="status==='ready'" :data="rows" row-key="pairing_id" data-testid="mcp-pairings" empty-text="已核实本账套没有助手配对">
      <el-table-column prop="client_name" label="客户端" min-width="160"/>
      <el-table-column label="授权范围" min-width="125"><template #default="{row}">{{ accessLabel(row.access) }}</template></el-table-column>
      <el-table-column label="状态" width="100"><template #default="{row}">{{ statusLabel(row.status) }}</template></el-table-column>
      <el-table-column label="操作" min-width="200"><template #default="{row}">
        <el-button v-if="row.status==='approved'&&publicMcpConfigs(row)" link data-testid="mcp-config" :disabled="busy" @click="showConfig(row)">复制连接配置</el-button>
        <span v-else-if="row.status==='approved'">暂无本机 EXE 配置</span>
        <el-button v-if="row.status!=='revoked'" link type="danger" data-testid="mcp-revoke" :disabled="busy" @click="revoke(row)">撤回授权</el-button>
      </template></el-table-column>
    </el-table>
    <el-dialog v-model="createVisible" title="连接新助手" width="min(530px, calc(100vw - 32px))" :close-on-click-modal="false" @closed="clearForm">
      <p>账本：{{ accountStore.currentAccount.name }}；真实登录：{{ authStore.username }}。</p>
      <el-form label-position="top">
        <el-form-item label="客户端自定义名称"><el-input v-model="clientName" :maxlength="80" placeholder="例如：本机 Codex" data-testid="mcp-client-name" /></el-form-item>
        <el-form-item label="授权范围"><el-radio-group v-model="access" data-testid="mcp-access-mode">
          <el-radio value="read">只读查询（默认）</el-radio><el-radio value="read_write">可申请入账及修改</el-radio>
        </el-radio-group></el-form-item>
        <el-checkbox v-if="access==='read_write'" v-model="writeReviewed">我明确允许此助手在当前账本提出写入操作，仍需系统业务与确认门禁</el-checkbox>
      </el-form>
      <p>首次请求只创建待批准配对，设备秘密在 Windows 当前用户安全存储里加密，不显示、不复制、不发送给外部助手。</p>
      <template #footer>
        <el-button :disabled="busy" @click="createVisible=false">取消</el-button>
        <el-button type="primary" :loading="busy" :disabled="!canRequest" @click="startPairing">生成一次性确认码</el-button>
      </template>
    </el-dialog>
    <el-dialog v-model="approveVisible" title="核对后批准本机助手" width="min(550px, calc(100vw - 32px))" :close-on-click-modal="false" @closed="clearCode">
      <template v-if="pending">
        <p>{{ pending.client_name }} · {{ accountStore.currentAccount.name }} · {{ accessLabel(pending.access) }}</p>
        <p>确认码仅在本次真实登录及当前账本有效，5分钟内最多5次，不能在别的聊天或客户端输入。</p>
        <p>请本人核对并输入下列一次性确认码：</p>
        <div class="pair-code" data-testid="mcp-pair-code">{{ pending.code }}</div>
        <p>服务有效期：{{ pending.expires_at || '待核，以服务端为准' }}</p>
        <el-input v-model="enteredCode" placeholder="本人输入8位确认码" maxlength="8" autocomplete="off" data-testid="mcp-pair-confirm-code"/>
      </template>
      <template #footer>
        <el-button :disabled="busy" @click="approveVisible=false">关闭（未授予权限）</el-button>
        <el-button type="primary" :loading="busy" :disabled="!canApprove" @click="approve">批准此配对</el-button>
      </template>
    </el-dialog>
    <el-dialog v-model="configVisible" title="复制本机助手连接配置" width="min(730px, calc(100vw - 32px))" @closed="configGrant=null">
      <p>仅含已准备的程序、工作区位置和公开配对编号，不含密码、短码或设备秘密。请在本机 AI 客户端自己的 MCP 设置中添加，不自动改动外部软件。</p>
      <el-radio-group v-model="format"><el-radio-button value="toml">Codex TOML</el-radio-button><el-radio-button value="json">通用 JSON</el-radio-button></el-radio-group>
      <el-input type="textarea" :rows="9" readonly :model-value="configText" data-testid="mcp-config-text"/>
      <p>配置不会恢复旧批准；以后系统授权撤回、停用、换账、恢复旧库会重新检验。需要重新配对时返回本页。</p>
      <template #footer><el-button type="primary" :disabled="!configText" @click="copyConfig">复制配置</el-button><el-button @click="configVisible=false">关闭</el-button></template>
    </el-dialog>
  </section>
</template>

<script setup>
import { computed,ref,onMounted,onUnmounted,watch } from 'vue'
import {ElMessageBox} from 'element-plus'
import {useAccountStore} from '../stores/account'
import {useAuthStore} from '../stores/auth'
import api from '../api/mcpAccess'
import {publicMcpConfigs} from '../utils/mcpPublicConfig'
import FlowGuidance from './FlowGuidance.vue'
const accountStore=useAccountStore(),authStore=useAuthStore()
const key=()=>JSON.stringify([accountStore.currentAccountId,accountStore.currentLedgerUid,accountStore.currentLedgerRevision,accountStore.currentLedgerGrant,accountStore.currentLedgerState,accountStore.selectionRevision,accountStore.instanceId,authStore.sessionRevision])
const capture=()=>({key:key(),options:{_boundAccountId:accountStore.currentAccountId,_boundLedgerUid:accountStore.currentLedgerUid,
  _boundLedgerRevision:accountStore.currentLedgerRevision,_boundLedgerGrant:accountStore.currentLedgerGrant,_boundInstanceId:accountStore.instanceId,_boundAuthSession:authStore.sessionRevision}})
const rows=ref([]),status=ref('loading'),busy=ref(false),notice=ref(''),noticeType=ref('warning')
const clientName=ref(''),access=ref('read'),writeReviewed=ref(false),createVisible=ref(false)
const pending=ref(null),enteredCode=ref(''),approveVisible=ref(false),configVisible=ref(false),format=ref('toml'),configGrant=ref(null)
let alive=true,loadId=0,pairScope=null
const same=scope=>alive&&scope?.key===key()
const canCreate=computed(()=>status.value==='ready'&&accountStore.currentLedgerWritable&&authStore.isLoggedIn&&!busy.value)
const hasPending=computed(()=>rows.value.some(row=>row.status==='pending'))
const canRequest=computed(()=>canCreate.value&&!hasPending.value&&clientName.value.trim().length>0&&
  (access.value==='read'||(access.value==='read_write'&&writeReviewed.value)))
const validRow=(row,scope)=>row&&typeof row.pairing_id==='string'&&/^[0-9a-f]{32}$/.test(row.pairing_id)&&
  Number.isInteger(row.account_id)&&String(row.account_id)===String(scope.options._boundAccountId)
  &&row.ledger_uid===scope.options._boundLedgerUid&&typeof row.client_name==='string'&&row.client_name.trim()!==''
  &&['pending','approved','expired','revoked'].includes(row.status)&&['read','read_write'].includes(row.access)
const samePairing=(row,expected,scope,state)=>validRow(row,scope)&&row.pairing_id===expected.pairing_id&&
  row.client_name===expected.client_name&&row.access===expected.access&&row.status===state
const canApprove=computed(()=>pending.value&&same(pairScope)&&accountStore.currentLedgerWritable&&status.value==='ready'
  &&rows.value.some(row=>samePairing(row,pending.value,pairScope,'pending'))
  &&/^[0-9]{8}$/.test(enteredCode.value)&&!busy.value)
const statusLabel=x=>({pending:'待批准',approved:'已批准',expired:'已过期',revoked:'已撤回'})[x]||'待核'
const accessLabel=x=>x==='read'?'只读查询':x==='read_write'?'可申请写入':'范围待核'
function message(text,type='warning'){notice.value=text;noticeType.value=type}
function clearForm(){clientName.value='';access.value='read';writeReviewed.value=false}
function clearCode(){pending.value=null;enteredCode.value='';pairScope=null}
async function reload(){
  const scope=capture(),run=++loadId;status.value='loading';rows.value=[]
  if(!scope.options._boundLedgerUid||!authStore.isLoggedIn){status.value='error';return false}
  try{
    const result=await api.listPairings(scope.options)
    if(!same(scope)||run!==loadId)return false
    if(!Array.isArray(result?.items)||!result.items.every(row=>validRow(row,scope))||
      new Set(result.items.map(row=>row.pairing_id)).size!==result.items.length)throw new Error('未核实的助手授权清单')
    rows.value=result.items;status.value='ready';return true
  }catch(e){if(same(scope)&&run===loadId)status.value='error';return false}
}
function openCreate(){
  if(!canCreate.value)return
  if(hasPending.value){message('当前还有待批准配对。若确认码已关闭，请先撤回该申请，再创建新配对。');return}
  clearForm();createVisible.value=true
}
async function startPairing(){
  if(!canRequest.value||busy.value)return
  const scope=capture(),requested={client_name:clientName.value.trim(),access:access.value}
  busy.value=true
  try{
    const result=await api.requestPairing(requested,scope.options)
    if(!same(scope))return
    createVisible.value=false
    if(!validRow(result,scope)||result.status!=='pending'||result.access!==requested.access||
       result.client_name!==requested.client_name||typeof result.code!=='string'||! /^[0-9]{8}$/.test(result.code)||
       typeof result.expires_at!=='string'||!Number.isFinite(Date.parse(result.expires_at))){
      message('配对申请结果待核，不会自动批准，请查询后撤回未使用申请。')
      await reload();return
    }
    const exact={...requested,pairing_id:result.pairing_id,code:result.code,expires_at:result.expires_at}
    const loaded=await reload()
    if(!same(scope))return
    if(!loaded||!rows.value.some(row=>samePairing(row,exact,scope,'pending'))){
      message('配对申请结果待核，不会自动批准，请查询后撤回未使用申请。');return
    }
    pending.value=exact;pairScope=scope;enteredCode.value='';approveVisible.value=true
  }catch(e){if(same(scope)){message('申请结果待核，请查询实际待批准配对；不自动重试。');createVisible.value=false;await reload()}}
  finally{if(alive)busy.value=false}
}
async function approve(){
  if(!canApprove.value)return
  const scope=pairScope,expected=pending.value,id=expected.pairing_id,code=enteredCode.value
  busy.value=true
  try{
    const result=await api.approvePairing(id,code,scope.options)
    if(!same(scope))return
    approveVisible.value=false;clearCode()
    const loaded=await reload()
    if(!same(scope))return
    const row=rows.value.find(x=>x.pairing_id===id)
    if(loaded&&samePairing(result,expected,scope,'approved')&&samePairing(row,expected,scope,'approved')){
      message('已核实此助手获得明确授权。','success')
      if(publicMcpConfigs(row))showConfig(row)
      else message('已批准，但没有核实可用的本机 MCP 程序路径。请从新版桌面应用打开本页。')
    }else message('批准结果仍待核，不要重复批准；请重新读取授权。')
  }catch(e){
    if(same(scope)){
      enteredCode.value=''
      message(e?.response?.data?.error?.message||'批准结果待核；请查询实际授权状态。')
      await reload()
      if(rows.value.find(x=>x.pairing_id===id)?.status!=='pending'){approveVisible.value=false;clearCode()}
    }
  }finally{if(alive)busy.value=false}
}
async function revoke(row){
  const scope=capture()
  if(busy.value||!same(scope)||status.value!=='ready'||!rows.value.includes(row)||row.status==='revoked')return
  try{await ElMessageBox.confirm('撤回 '+row.client_name+' 的授权？当前运行中的助手也将失去本账套访问权。','确认撤回助手授权',{confirmButtonText:'撤回授权',cancelButtonText:'取消',type:'warning'})}catch{return}
  if(!same(scope)||busy.value)return
  busy.value=true
  try{
    const result=await api.revokePairing(row.pairing_id,{_boundInstanceId:scope.options._boundInstanceId,_boundAuthSession:scope.options._boundAuthSession})
    if(!same(scope))return
    const received=await reload()
    if(!same(scope))return
    if(received&&result?.pairing_id===row.pairing_id&&result.status==='revoked'&&
      rows.value.find(x=>x.pairing_id===row.pairing_id)?.status==='revoked'){
      if(result.local_secret_removed===false)message('授权已撤回；本机凭据删除未完成，但撤权仍生效。')
      else message('已核实授权撤回，旧助手不能继续使用。','success')
    }else message('撤回结果仍待核，请重新读取授权。')
  }catch(e){if(same(scope)){message('撤回结果尚未核实，请重新读取，不自动重试。');await reload()}}
  finally{if(alive)busy.value=false}
}
function showConfig(row){
  if(!publicMcpConfigs(row))return
  configGrant.value=row;format.value='toml';configVisible.value=true
}
const configText=computed(()=>publicMcpConfigs(configGrant.value)?.[format.value]||'')
async function copyConfig(){
  const scope=capture(),text=configText.value
  if(!text)return
  try{await navigator.clipboard.writeText(text);if(same(scope))message('已复制本机连接配置。','success')}
  catch{if(same(scope))message('剪贴板不可用，请选择上方配置文本手动复制。')}
}
watch(key,()=>{loadId++;clearCode();clearForm();createVisible.value=false;approveVisible.value=false;configVisible.value=false;configGrant.value=null;notice.value='';reload()})
onMounted(reload)
onUnmounted(()=>{alive=false;loadId++;clearCode()})
</script>
<style scoped>
.pairing-panel{max-width:920px}
.pair-code{font-size:28px;font-weight:700;letter-spacing:5px;margin:15px 0}
</style>
