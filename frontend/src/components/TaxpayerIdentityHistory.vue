<template>
  <el-dialog :model-value="true" title="纳税身份历史" width="min(880px, calc(100vw - 32px))" @close="$emit('close')">
    <p>账本：{{ scope.name }}。当前账本资料：{{ label(accountStore.currentAccount.taxpayer_type) }}。历史生效日或依据缺失时待核，不能用今天或名称代替。</p>
    <el-alert v-if="!writable" title="当前只可查询。变更、确认及更正须本账套管理员，且账本启用。" type="info" :closable="false"/>
    <el-alert v-if="notice" :title="notice" :type="noticeType" :closable="false" show-icon/>
    <el-button size="small" :disabled="busy" @click="refresh">重新读取</el-button>
    <el-button v-if="writable" type="primary" size="small" :disabled="busy || !verified" @click="edit('change')">新增身份变更</el-button>
    <el-table v-if="verified" :data="rows" v-loading="loading" row-key="id" empty-text="服务已核实无可展示的身份记录">
      <el-table-column label="身份" min-width="104"><template #default="{row}">{{ label(row.taxpayer_type) }}</template></el-table-column>
      <el-table-column label="实际生效日" min-width="116"><template #default="{row}">{{ row.effective_date || '待核' }}</template></el-table-column>
      <el-table-column label="状态" min-width="110"><template #default="{row}">{{ row.superseded_by_id ? '已更正（原记录保留）' : row.confirmation_status==='confirmed' ? '已确认' : '待确认' }}</template></el-table-column>
      <el-table-column prop="basis" label="生效依据" min-width="180"><template #default="{row}">{{ row.basis || '待核' }}</template></el-table-column>
      <el-table-column v-if="writable" label="历史操作" min-width="110"><template #default="{row}">
        <template v-if="!row.superseded_by_id">
          <el-button v-if="row.confirmation_status==='unconfirmed' && row.effective_date" link :disabled="busy" @click="edit('confirm',row)">确认</el-button>
          <el-button link :disabled="busy" @click="edit('correction',row)">更正</el-button>
        </template>
      </template></el-table-column>
    </el-table>
    <el-empty v-else-if="!loading" description="身份历史尚未核实"/>
    <section v-if="draft" class="identity-review">
      <h3>{{ modes[draft.mode] }}</h3>
      <p>原事实：{{ draft.original ? label(draft.original.taxpayer_type)+'，'+(draft.original.effective_date || '生效日待核') : label(accountStore.currentAccount.taxpayer_type) }}。</p>
      <template v-if="draft.mode!=='confirm'">
        <el-form label-position="top">
          <el-form-item label="真实纳税身份"><el-radio-group v-model="draft.taxpayer_type" :disabled="reviewing || busy">
            <el-radio v-for="option in taxpayerOptions" :key="option.value" :value="option.value">{{ option.label }}</el-radio>
          </el-radio-group><p v-if="taxpayerOptions.length===0">纳税身份选项尚未核实，重新读取系统选项后再提交。</p></el-form-item>
          <el-form-item label="主管机关确认的实际生效日"><el-date-picker v-model="draft.effective_date" type="date" value-format="YYYY-MM-DD" placeholder="请选择实际生效日" :disabled="reviewing || busy" /></el-form-item>
          <el-form-item label="生效依据（必须是真实依据）"><el-input v-model="draft.basis" type="textarea" :rows="2" placeholder="请填写实际通知、文书或其他有效依据" :disabled="reviewing || busy" /></el-form-item>
        </el-form>
      </template>
      <template v-else><p>原待核事实：{{ draft.original.effective_date }}；原有文字 {{ draft.original.basis || '缺失' }}。它不是本次实际核实的依据。</p>
        <el-form label-position="top"><el-form-item label="本人核实的真实生效依据"><el-input v-model="draft.basis" type="textarea" :rows="2" placeholder="必须写明实际核实的主管机关/文书依据" :disabled="reviewing || busy"/></el-form-item></el-form>
      </template>
      <el-alert title="生效日影响所属期税务口径；已申报、已结账或存在冲突时，仍由服务检验。更正保留原记录，不覆盖历史。" type="warning" :closable="false"/>
      <template v-if="reviewing">
        <p data-testid="taxpayer-review">请确认：{{ modes[draft.mode] }}；{{ label(draft.taxpayer_type) }}；实际生效日 {{ draft.effective_date }}；依据 {{ draft.basis }}。</p>
        <el-button type="danger" :loading="busy" :disabled="!writable || !ready" @click="submit">确认提交上述事实</el-button>
      </template>
      <el-button v-else type="primary" :disabled="!ready || busy" @click="reviewing=true">核对拟提交事实</el-button>
      <el-button :disabled="busy" @click="reset">取消（不写入）</el-button>
    </section>
  </el-dialog>
</template>

<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import api from '../api/accounts'
import { useAccountStore } from '../stores/account'
import { useAuthStore } from '../stores/auth'
import { useEnumsStore } from '../stores/enums'
import { readTaxpayerIdentityRows } from '../utils/taxReadFacts'

const emit=defineEmits(['close','changed'])
const accountStore=useAccountStore(),authStore=useAuthStore(),enumsStore=useEnumsStore()
const getKey=()=>JSON.stringify([accountStore.currentAccountId,accountStore.currentLedgerUid,
  accountStore.currentLedgerRevision,accountStore.currentLedgerGrant,accountStore.currentLedgerState,accountStore.selectionRevision,accountStore.instanceId,authStore.sessionRevision])
const scope={key:getKey(),id:accountStore.currentAccountId,name:accountStore.currentAccount.name,
  options:{_boundAccountId:accountStore.currentAccountId,_boundLedgerUid:accountStore.currentLedgerUid,
    _boundLedgerRevision:accountStore.currentLedgerRevision,_boundLedgerGrant:accountStore.currentLedgerGrant,_boundInstanceId:accountStore.instanceId,_boundAuthSession:authStore.sessionRevision}}
let alive=true, readId=0
onUnmounted(()=>{alive=false;readId++})
const same=()=>alive&&scope.key===getKey()
const writable=computed(()=>same()&&authStore.isAdmin&&accountStore.currentLedgerWritable)
const rows=ref([]),verified=ref(false),loading=ref(false),busy=ref(false),notice=ref(''),noticeType=ref('warning')
const draft=ref(null),reviewing=ref(false)
const modes={change:'新增纳税身份变更',confirm:'确认历史身份',correction:'更正历史身份'}
const label=type=>type?enumsStore.getLabel('taxpayer_type',type):'待核'
const taxpayerOptions=computed(()=>{
  const values=enumsStore.getValues('account_setup_taxpayer_type')
  return enumsStore.loaded&&Array.isArray(values)?values.map(value=>({value,label:label(value)})):[]
})
const ready=computed(()=>writable.value&&verified.value&&draft.value&&taxpayerOptions.value.some(option=>option.value===draft.value.taxpayer_type)
  &&typeof draft.value.effective_date==='string'&&/^\d{4}-\d{2}-\d{2}$/.test(draft.value.effective_date)&&Boolean(draft.value.basis.trim()))
function reset(){draft.value=null;reviewing.value=false}
function message(text,type='warning'){notice.value=text;noticeType.value=type}
async function refresh(){
  const run=++readId
  loading.value=true;verified.value=false;rows.value=[]
  try{
    await enumsStore.fetchEnums()
    if(!same()||run!==readId)return false
    if(!enumsStore.loaded)throw new Error('纳税身份确认状态尚未核实')
    const actual=await api.getTaxpayerIdentities(scope.id,scope.options)
    if(!same()||run!==readId)return false
    rows.value=readTaxpayerIdentityRows(actual,enumsStore.enums);verified.value=true
    return true
  }catch(e){if(same()&&run===readId)message(e?.response?.data?.error?.message||'未能核实身份历史，请重新读取。');return false}
  finally{if(same()&&run===readId)loading.value=false}
}
function edit(mode,row){
  if(!writable.value||!verified.value||busy.value)return
  if(row?.superseded_by_id||(mode!=='change'&&!rows.value.includes(row)))return
  draft.value={mode,original:row?{...row}:null,taxpayer_type:mode==='confirm'?row.taxpayer_type:'',
    effective_date:mode==='confirm'?row.effective_date:'',basis:''}
  reviewing.value=false;notice.value=''
}
async function submit(){
  if(!same()||!ready.value||!reviewing.value||busy.value)return
  const d={...draft.value},priorIds=new Set(rows.value.map(row=>row.id))
  const data={taxpayer_type:d.taxpayer_type,effective_date:d.effective_date,basis:d.basis.trim()}
  busy.value=true;reset()
  try{
    if(d.mode==='confirm')await api.confirmTaxpayerIdentity(scope.id,d.original.id,{basis:data.basis},scope.options)
    else if(d.mode==='correction')await api.correctTaxpayerIdentity(scope.id,d.original.id,data,scope.options)
    else await api.updateAccount(scope.id,{name:scope.name,...data},scope.options._boundLedgerUid,scope.options)
    if(!same())return
    const result=await refresh()
    if(!same())return
    const found=rows.value.find(row=>!priorIds.has(row.id)&&!row.superseded_by_id
      &&row.taxpayer_type===data.taxpayer_type&&row.effective_date===data.effective_date&&row.basis===data.basis&&row.confirmation_status==='confirmed')
    const original=rows.value.find(row=>row.id===d.original?.id)
    if(result&&found&&(d.mode==='change'||original?.superseded_by_id===found.id)){
      message('已重新读取并核实本次身份事实，历史记录仍保留。','success')
      emit('changed')
    } else message('原次已提交，但结果仍待核实。不要重复提交；请重新读取历史。')
  }catch(e){
    if(!same())return
    message((e?.response?.data?.error?.message||'本次结果未核实')+'。请核对实际历史，不要重复提交。')
    await refresh()
  }finally{if(alive)busy.value=false}
}
onMounted(refresh)
</script>

<style scoped>
.identity-review{border-top:1px solid var(--el-border-color);margin-top:1rem;padding-top:.75rem}
</style>
