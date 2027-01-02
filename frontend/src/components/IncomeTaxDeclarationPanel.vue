<template>
  <el-card shadow="never" class="it-declaration">
    <template #header><strong>企业所得税实际申报记录 · {{ period }}</strong></template>
    <FlowGuidance title="实际回执不是上方系统估算" check>按真正申报回执逐项登记；缺证留空，不拿估算或上次金额补零。这里只维护本地事实，不向税务平台提交、不付款。更正创建新活动版本并保留原始记录。</FlowGuidance>
    <el-alert v-if="status==='error'" title="申报历史尚未核实，暂不能登记或更正。" type="warning" :closable="false" />
    <el-button size="small" :disabled="busy" @click="reload">读取实际版本</el-button>
    <el-button v-if="taxScope.account.currentLedgerWritable" type="primary" size="small" :disabled="status!=='ready'||busy" @click="open">
      {{ current?'新增更正版本':'登记实际申报记录' }}</el-button>
    <TaxVersionHistory v-if="status==='ready'" kind="income_tax" :rows="rows"/>
    <el-dialog v-model="visible" :title="draft.expected_current_id?'新增企业所得税更正版本':'登记实际企业所得税'" width="min(640px, calc(100vw - 28px))" :close-on-click-modal="false">
      <p>所属期：{{ period }}。<span v-if="draft.expected_current_id">原活动事实 #{{ draft.expected_current_id }}，保留原回执。</span></p>
      <el-form label-position="top">
        <el-form-item v-for="field in amountFields" :key="field.key" :label="field.label">
          <el-input-number v-model="draft[field.key]" :precision="2" :step="0.01" :controls="false"
            :placeholder="field.required?'照回执明确填写（无此项请显式填0）':'缺证留空'" style="width:100%"/>
        </el-form-item>
        <el-form-item label="真实申报表版本（证据未载明可留空）">
          <el-input v-model="draft.form_version" placeholder="照原件录入，勿根据上方估算推断"/>
        </el-form-item>
        <el-form-item label="实际申报日"><el-date-picker v-model="draft.declared_at" type="date" value-format="YYYY-MM-DD" placeholder="缺证留空" clearable /></el-form-item>
        <el-form-item label="实际回执依据"><el-input v-model="draft.source_evidence" type="textarea" placeholder="填真实回执/申报依据，缺证不编造"/></el-form-item>
        <el-form-item v-if="draft.expected_current_id" label="实际更正原因"><el-input v-model="draft.revision_reason" type="textarea" placeholder="说明本次为什么更正"/></el-form-item>
        <el-form-item label="备注"><el-input v-model="draft.notes" type="textarea" /></el-form-item>
      </el-form>
      <template #footer><el-button :disabled="busy" @click="visible=false">取消（不写入）</el-button>
        <el-button type="primary" :disabled="!ready" :loading="busy" @click="save">核对并保存事实</el-button></template>
    </el-dialog>
  </el-card>
</template>

<script setup>
import { ref,computed,watch } from 'vue'
import {ElMessage,ElMessageBox} from 'element-plus'
import {declareIncomeTax} from '../api/taxDeclaration'
import {useTaxVersionScope,sameTaxMoney,taxDay,taxFactText,findSavedDeclarationVersion} from '../composables/useTaxVersionScope'
import {handleError} from '../utils/errorHandler'
import TaxVersionHistory from './TaxVersionHistory.vue'
import FlowGuidance from './FlowGuidance.vue'
const props=defineProps({period:{type:String,required:true}})
const taxScope=useTaxVersionScope()
const rows=ref([]),current=ref(null),status=ref('loading'),visible=ref(false),busy=ref(false),draft=ref({})
let generation=0,scopeOfDraft=null
const amountFields=[
  {key:'declared_prepaid_cumulative',label:'本年累计已预缴所得税'},
  {key:'tax_supplement',label:'本期实际应补（退）所得税'},
  {key:'actual_tax_payable',label:'实际应纳所得税额'},
  {key:'reduction_amount',label:'实际减免所得税额'},
  {key:'special_business_prepaid',label:'特定业务预缴所得税（无此项明确填0）',required:true}
]
const ready=computed(()=>visible.value&&status.value==='ready'&&taxScope.account.currentLedgerWritable&&taxScope.same(scopeOfDraft)&&!busy.value
  &&amountFields.every(field=>draft.value[field.key]===null?!field.required:Number.isFinite(draft.value[field.key]))
  &&draft.value.special_business_prepaid>=0&&(!/^\d{4}$/.test(props.period)||draft.value.special_business_prepaid===0)
  &&(!draft.value.expected_current_id||(draft.value.revision_reason.trim()&&draft.value.source_evidence.trim())))
async function reload(){
 const scope=taxScope.capture(),period=props.period,run=++generation
 current.value=null;rows.value=[];status.value='loading'
 try{
  const actual=await taxScope.versions('income_tax',period,scope)
  if(taxScope.same(scope)&&run===generation&&period===props.period){current.value=actual.current;rows.value=actual.rows;status.value='ready'}
 }catch(e){if(taxScope.same(scope)&&run===generation){status.value='error';handleError(e,{defaultMsg:'所得税实际版本读取失败'})}}
}
function open(){
 if(status.value!=='ready'||busy.value||!taxScope.account.currentLedgerWritable)return
 scopeOfDraft=taxScope.capture()
 const old=current.value
 const fields=Object.fromEntries(amountFields.map(field=>[field.key,old?.[field.key+'_l1']==null?null:Number(old[field.key+'_l1'])]))
 draft.value={...fields,expected_current_id:old?.id??null,declared_at:null,source_evidence:'',revision_reason:'',form_version:old?.form_version||'',notes:old?.notes||''}
 visible.value=true
}
async function save(){
 const scope=scopeOfDraft,period=props.period,f={...draft.value},force=f.expected_current_id!=null
 if(!ready.value||!taxScope.same(scope))return
 try{
  await ElMessageBox.confirm([period+'企业所得税 '+(force?'更正原活动 #'+f.expected_current_id:'首次登记'),
    ...amountFields.map(field=>field.label+'：'+taxFactText(f[field.key])),
    '实际申报日 '+taxFactText(f.declared_at),'依据 '+taxFactText(f.source_evidence),
    ...(force?['更正原因 '+f.revision_reason,'保留原事实、旧凭据，不覆盖']:[])].join('\n'),
    '确认实际所得税申报版本',{confirmButtonText:'确认保存事实',cancelButtonText:'取消',type:'warning'})
 }catch{return}
 if(!ready.value||!taxScope.same(scope)||period!==props.period||JSON.stringify(f)!==JSON.stringify(draft.value))return
 busy.value=true
 try{
  const result=await declareIncomeTax(period,f,force,scope.headers)
  if(!taxScope.same(scope)||period!==props.period)return
  visible.value=false;await reload()
  if(!taxScope.same(scope)||period!==props.period)return
  const saved=findSavedDeclarationVersion(rows.value,result)
  if(saved&&amountFields.every(field=>sameTaxMoney(saved[field.key+'_l1'],f[field.key]))&&taxDay(saved.declared_at)===taxDay(f.declared_at)
    &&(saved.source_evidence||'')===(f.source_evidence||'')&&(!force||saved.revision_reason===f.revision_reason)){
    if(saved.is_current&&(saved.supersedes_id??null)===(f.expected_current_id??null))ElMessage.success('已核实本地实际申报版本 #'+saved.id+'，不是税务平台申报或付款。')
    else ElMessage.warning('原次版本 #'+saved.id+' 已保存为历史；请核对当前活动版本。')
  }else ElMessage.warning('已返回申报请求，但真实版本尚未核实；请读取历史，不要重复提交。')
 }catch(e){if(taxScope.same(scope)&&period===props.period){visible.value=false;handleError(e,{defaultMsg:'实际所得税申报结果待核'});await reload()}}
 finally{busy.value=false}
}
watch([()=>props.period,taxScope.key],()=>{scopeOfDraft=null;visible.value=false;reload()},{immediate:true})
</script>
<style scoped>.it-declaration{margin-top:16px}</style>
