<template>
  <section data-testid="account-members-panel">
    <FlowGuidance title="仅管理左侧当前账本的成员权限" check>
      工作区登录账号与账本成员分别管理。普通成员撤回仅使该用户此账本的授权代际、关联设备与旧页面失效，不删除用户、不退出其他仍合法的账本。重新授予为新授权，不复活旧批准。全局管理员并不依赖单独成员关系，移除成员关系不会撤回其全局权限。
    </FlowGuidance>
    <p>当前账本：{{ authority.account.currentAccount.name || '待核' }}。</p>
    <el-alert v-if="!authority.account.currentLedgerWritable" title="当前非启用或权限待核：只读成员记录，不允许授予或撤回。" type="warning" :closable="false"/>
    <el-alert v-if="status==='error'" title="成员事实未核实；不能当作没有成员。" type="warning" :closable="false"/>
    <el-alert v-if="notice" :title="notice" :type="noticeType" :closable="false" show-icon/>
    <el-button size="small" :disabled="busy" @click="reload">重新读取</el-button>
    <el-button v-if="authority.auth.isAdmin" type="primary" size="small" :disabled="!canWrite||!candidatesReady" @click="openGrant">明确授予成员</el-button>
    <el-table v-if="status==='ready'" :data="members" row-key="user_id" empty-text="已核实没有单独授予的成员记录">
      <el-table-column prop="username" label="用户" min-width="150"/>
      <el-table-column label="当前工作区角色" min-width="130"><template #default="{row}">{{ row.role==='admin'?'全局管理员':'普通用户' }}</template></el-table-column>
      <el-table-column prop="created_at" label="授予记录时间" min-width="160"/>
      <el-table-column label="权限操作" min-width="140"><template #default="{row}">
        <span v-if="row.role==='admin'">由全局管理员权限决定</span><el-button v-else type="danger" link :disabled="!canWrite" @click="revoke(row)">撤回该账本授权</el-button>
      </template></el-table-column>
    </el-table>
    <el-dialog v-model="grantVisible" title="仅授予当前账本权限" width="min(480px, calc(100vw - 32px))">
      <p>目标账本：{{ authority.account.currentAccount.name }}。选择已经存在、实际启用的普通用户；不更改其全工作区角色。</p>
      <el-select v-model="selected" placeholder="明确选择用户" filterable style="width:100%">
        <el-option v-for="user in eligible" :key="user.id" :value="user.id" :label="user.username+' (#'+user.id+')'"/>
      </el-select>
      <p v-if="candidatesReady&&!eligible.length">已核实无其它符合条件的普通用户。</p>
      <template #footer><el-button :disabled="busy" @click="grantVisible=false">取消</el-button>
        <el-button type="primary" :disabled="!canGrant" :loading="busy" @click="grant">确认授予本账本成员</el-button></template>
    </el-dialog>
  </section>
</template>
<script setup>
import { computed,ref,watch } from 'vue'
import { ElMessageBox } from 'element-plus'
import api from '../api/accountMembers'
import {createLedgerScope} from '../utils/ledgerScope'
import FlowGuidance from './FlowGuidance.vue'
const authority=createLedgerScope()
const members=ref([]),users=ref([]),status=ref('loading'),busy=ref(false),notice=ref(''),noticeType=ref('warning')
const candidatesReady=ref(false),selected=ref(null),grantVisible=ref(false)
let readId=0,grantScope=null
const canWrite=computed(()=>status.value==='ready'&&!busy.value&&authority.account.currentLedgerWritable&&authority.auth.isAdmin)
const eligible=computed(()=>users.value.filter(user=>user.is_active===true&&user.role!=='admin'&&!members.value.some(member=>member.user_id===user.id)))
const canGrant=computed(()=>canWrite.value&&candidatesReady.value&&authority.same(grantScope)&&eligible.value.some(user=>user.id===selected.value))
function message(text,type='warning'){notice.value=text;noticeType.value=type}
async function reload(){
 const snapshot=authority.capture(),run=++readId
 status.value='loading';members.value=[];users.value=[];candidatesReady.value=false
 if(!snapshot.verified||!authority.auth.isAdmin){status.value='error';return false}
 try{
  const result=await api.listAccountMembers(snapshot.api._boundAccountId,snapshot.api)
  if(!authority.same(snapshot)||run!==readId)return false
  if(!Array.isArray(result)||result.some(row=>!Number.isInteger(row.user_id)||typeof row.username!=='string'))throw new Error('成员事实未核实')
  members.value=result;status.value='ready'
 }catch(e){if(authority.same(snapshot)&&run===readId){status.value='error';message('无法核实成员原记录，请重新读取。')};return false}
 try{
  const result=await api.listMembershipCandidates({_boundInstanceId:snapshot.api._boundInstanceId,_boundAuthSession:snapshot.api._boundAuthSession})
  if(authority.same(snapshot)&&run===readId&&Array.isArray(result?.users)){
   users.value=result.users.filter(user=>Number.isInteger(user.id)&&typeof user.username==='string')
   candidatesReady.value=true
  }
 }catch(e){if(authority.same(snapshot)&&run===readId)message('成员列表已核实，但暂不能读取候选用户。')}
 return authority.same(snapshot)&&run===readId&&status.value==='ready'
}
function openGrant(){
 if(!canWrite.value||!candidatesReady.value)return
 grantScope=authority.capture();selected.value=null;grantVisible.value=true
}
async function grant(){
 if(!canGrant.value)return
 const snapshot=grantScope,id=selected.value,user=eligible.value.find(row=>row.id===id)
 try{await ElMessageBox.confirm('明确将 '+user.username+' 加入「'+authority.account.currentAccount.name+'」？仅授予此账本，旧撤回授权不会复活。','授予账本成员',{confirmButtonText:'确认授予',cancelButtonText:'取消',type:'warning'})}catch{return}
 if(!canGrant.value||selected.value!==id||!authority.same(snapshot))return
 busy.value=true
 try{
  const result=await api.grantAccountMember(snapshot.api._boundAccountId,id,snapshot.api)
  if(!authority.same(snapshot))return
  grantVisible.value=false
  const ok=await reload()
  if(!authority.same(snapshot))return
  if(ok&&result?.user_id===id&&members.value.some(row=>row.user_id===id))message('已读取并核实 '+user.username+' 的当前账本成员资格。','success')
  else message('授予结果待核，请读取实际成员，不自动重复授予。')
 }catch(e){if(authority.same(snapshot)){grantVisible.value=false;message(e?.response?.data?.error?.message||'授予结果待核');await reload()}}
 finally{busy.value=false}
}
async function revoke(row){
 const snapshot=authority.capture()
 if(!canWrite.value||row.role==='admin'||!members.value.includes(row))return
 try{await ElMessageBox.confirm('将 '+row.username+' 从「'+authority.account.currentAccount.name+'」撤回？只撤当前账本授权，其关联助手及旧页面失效；不删除用户、不退出其它仍合法的账本。','确认撤回该账本成员',{confirmButtonText:'确认撤回',cancelButtonText:'取消',type:'warning'})}catch{return}
 if(!canWrite.value||!authority.same(snapshot)||!members.value.some(member=>member.user_id===row.user_id&&member.role!=='admin'))return
 busy.value=true
 try{
  const result=await api.revokeAccountMember(snapshot.api._boundAccountId,row.user_id,snapshot.api)
  if(!authority.same(snapshot))return
  const ok=await reload()
  if(!authority.same(snapshot))return
  if(ok&&String(result?.account_id)===String(snapshot.api._boundAccountId)&&result.user_id===row.user_id&&!members.value.some(member=>member.user_id===row.user_id)){
    const next=authority.account.accounts.find(account=>account.id===result.new_default_account_id)
    message('已核实撤回 '+row.username+' 的此账本授权。'+(result.default_account_moved?'服务已调整其默认账本：'+(next?.name||('#'+result.new_default_account_id))+'；其他合法登录仍可用。':''),'success')
  }else message('撤回结果待核，不应当作用户已经失去授权，请重新读取。')
 }catch(e){if(authority.same(snapshot)){message(e?.response?.data?.error?.message||'撤回结果待核，请重新读取。');await reload()}}
 finally{busy.value=false}
}
watch(authority.key,()=>{grantVisible.value=false;grantScope=null;notice.value='';reload()},{immediate:true})
</script>
