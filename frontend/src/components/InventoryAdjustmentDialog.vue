<template>
  <el-dialog :model-value="visible" title="库存盘点 / 原次核对" width="min(740px, calc(100vw - 28px))" :close-on-click-modal="false" @update:model-value="$emit('update:visible',$event)">
    <FlowGuidance title="实物总数、实际日期和原因必须明确" data-testid="inventory-count-next" check>盘点填写实际清点后的总数；不是增加/减少几件，不替代采购和销售出入库。未核对的原次由服务保存，关掉窗口或再次进入也先读取原次。</FlowGuidance>
    <el-alert v-if="loading" title="正在读取同账本的服务器原次" type="info" :closable="false"/>
    <el-alert v-if="error" :title="error" type="warning" :closable="false"/>
    <template v-if="attempt">
      <el-alert v-if="!unknown && isResolutionOnlyAttempt(attempt)" :title="resolutionOnlyMessage(attempt)" type="warning" :closable="false"/>
      <el-alert v-if="unknown" title="原次状态或授权未能核实，只能重新查询；不另建一笔。" type="warning" :closable="false"/>
      <div v-else-if="attempt.state==='reserved'">
        <p>原次商品 {{attempt.review.product_name||'#'+attempt.review.product_id}} · 盘点实际日期 {{attempt.review.adjust_date}}。</p>
        <p>实盘总量 {{attempt.review.quantity ?? attempt.review.target_quantity ?? '待核'}}；原因 {{attempt.review.reason||'待核'}}。<span v-if="!isResolutionOnlyAttempt(attempt)">如已换登录/授权，重新确认同一原次。</span></p>
      </div>
    </template>
    <template v-if="detail">
      <h3>实际原盘点单 #{{detail.original_receipt.adjustment_id}}</h3>
      <p>商品 #{{detail.original_receipt.product_id}}，盘点日 {{detail.original_receipt.adjust_date}}，原目标数 {{valueText(detail.original_receipt.target_quantity)}}，原差额 {{valueText(detail.original_receipt.delta)}}，原金额 {{valueText(detail.original_receipt.amount)}} 元。</p>
      <p>库存移动 #{{detail.original_receipt.stock_move_id}}；原过渡凭证 <router-link :to="{path:'/finance/books',query:{tab:'journal',move_id:detail.original_receipt.transition_voucher_id}}">#{{detail.original_receipt.transition_voucher_id}}</router-link>。</p>
      <p>实际当前数量 {{valueText(detail.current.quantity)}}、库存价值 {{valueText(detail.current.total_value)}} 元、平均成本 {{valueText(detail.current.average_cost)}}。历史盘点事实与当前结果分别读取。</p>
      <el-alert v-if="detail.current.posting_status==='needs_review'" title="原盘点库存及凭证链待核，只读保留事实，不办理审批、冲回或结束原次。" type="warning" :closable="false"/>
      <p v-else-if="detail.current.reversed===true">此原次已冲红，不可再入账或审批。</p>
      <p v-else-if="detail.current.approval_voucher_id">审批凭证 <router-link :to="{path:'/finance/books',query:{tab:'journal',move_id:detail.current.approval_voucher_id}}">#{{detail.current.approval_voucher_id}}</router-link>；实际审批日期 {{detail.current.approval_date??'待核'}}。</p>
      <template v-else-if="detail.current.posting_status==='posted'&&detail.current.reversed===false&&detail.current.approval_voucher_id===null&&scope?.writable">
        <h4>审批原盘点单</h4>
        <el-form label-position="top">
          <el-form-item label="实际批准日期" required><el-date-picker v-model="approveDate" value-format="YYYY-MM-DD" type="date" placeholder="实际日期" :disabled="busy"/></el-form-item>
          <el-form-item label="已核实处置依据" required><el-select v-model="disposition" :disabled="busy" placeholder="选择实际批准的处置">
            <el-option v-for="item in dispositions" :key="item.value" :label="item.label" :value="item.value"/>
          </el-select></el-form-item>
          <el-form-item v-if="disposition==='gain'" label="实际批准转销科目"><el-select v-model="gainAccount" :disabled="busy" placeholder="选择获批科目"><el-option v-for="item in gainAccounts" :key="item.value" :value="item.value" :label="item.label"/></el-select></el-form-item>
        </el-form>
        <el-alert v-if="!dispositions.length||enums.isError" title="实际审批处置选项尚未核实，重新读取后才能审批。" type="warning" :closable="false"/><el-button :loading="busy" :disabled="!canApprove" @click="approve">核对并审批此原单</el-button>
      </template>
      <section v-if="detail.current.posting_status==='posted'&&detail.current.reversed===false&&scope?.writable">
        <el-divider>按实际原盘点期间冲回</el-divider>
        <p>原盘点日期 {{detail.original_receipt.adjust_date}}、过渡凭证 #{{detail.original_receipt.transition_voucher_id}}。如已审批：按实际原审批凭证 #{{detail.current.approval_voucher_id||'无'}}（实际批准日期 {{detail.current.approval_date??'待核'}}）及其实际原期间反向。关期或缺原凭证则由服务明确拒绝，不改写历史业务日期，不代替采购/销售退货。</p>
        <el-input v-model="reverseReason" type="textarea" placeholder="填写真实冲回依据" :maxlength="500" :disabled="busy"/>
        <el-button type="danger" :loading="busy" :disabled="!canReverse" @click="reverse">确认冲回这一原盘点</el-button>
      </section>
    </template>
    <template v-else-if="ready&&!attempt&&row">
      <p>商品 {{row.product_name}}（#{{row.product_id}}）；打开时已读库存 {{valueText(row.quantity)}}。提交时服务器重新核实实际历史。</p>
      <el-form label-position="top">
        <el-form-item label="实际盘点总数" required><el-input-number v-model="quantity" :precision="0" :min="0" placeholder="实盘总数" :disabled="busy"/></el-form-item>
        <el-form-item label="实际清点日期" required><el-date-picker v-model="date" type="date" value-format="YYYY-MM-DD" placeholder="实际日期" :disabled="busy"/></el-form-item>
        <el-form-item label="调整原因" required><el-input v-model="reason" type="textarea" :maxlength="500" placeholder="真实盘盈、盘亏或损坏原因" :disabled="busy"/></el-form-item>
        <el-form-item v-if="Number.isInteger(quantity)&&quantity>Number(row.quantity)" label="确有来源的盘盈估值单价（必要时填）"><el-input-number v-model="unitCost" :min="0" :precision="6" placeholder="未核实请留空" :disabled="busy"/></el-form-item>
      </el-form>
    </template>
    <template v-if="ready&&!attempt&&row&&!detail">
      <el-divider>按确切原单查看已结束盘点</el-divider>
      <el-input-number v-model="lookupId" :min="1" :precision="0" placeholder="原盘点单号"/>
      <el-button :disabled="busy||!positive(lookupId)" @click="lookup">读取原单</el-button>
    </template>
    <el-empty v-if="ready&&!attempt&&!row" description="已核实没有待处理原次；请从实际商品行开始盘点。"/>
    <template #footer>
      <el-button :disabled="busy" @click="$emit('update:visible',false)">关闭</el-button>
      <el-button :disabled="busy" :loading="loading" @click="reload">重新读取原次</el-button>
      <el-button v-if="!attempt&&!detail&&row" type="primary" :loading="busy" :disabled="!canPrepare" @click="prepare">确认盘点并登记待审批原次</el-button>
      <template v-if="attempt&&!unknown">
        <el-button v-if="attempt.state==='reserved'" :disabled="busy||!scope?.writable" @click="finish('discard_not_recorded')">放弃确定未入账的原次</el-button>
        <el-button v-if="attempt.state==='reserved' && !isResolutionOnlyAttempt(attempt)" type="primary" :disabled="busy||!scope?.writable" @click="retry">核对或重试此原次</el-button>
        <el-button v-if="attempt.state==='committed'&&detail" type="primary" :disabled="busy||!scope?.writable" @click="finish('acknowledge_recorded')">已核对原单，结束本次</el-button>
      </template>
    </template>
  </el-dialog>
</template>
<script setup>
import {ref,computed,watch,onBeforeUnmount} from 'vue'
import {ElMessage,ElMessageBox} from 'element-plus'
import FlowGuidance from './FlowGuidance.vue'
import attempts from '../api/businessAttempts'
import products from '../api/products'
import {decodeFields,DecodeError} from '../composables/readResource'
import {createLedgerScope} from '../utils/ledgerScope'
import {useEnumsStore} from '../stores/enums'
import {attemptReviewParameters,canResolveAttempt,isResolutionOnlyAttempt,resolutionOnlyMessage} from '../utils/attemptReview'
const enums=useEnumsStore()
const props=defineProps({visible:Boolean,row:{type:Object,default:null}})
const emit=defineEmits(['update:visible','saved'])
const authority=createLedgerScope(),scope=ref(null),entry='inventory_adjust'
const attempt=ref(null),detail=ref(null),ready=ref(false),busy=ref(false),loading=ref(false),error=ref('')
const quantity=ref(null),date=ref(''),reason=ref(''),unitCost=ref(null),lookupId=ref(null)
const approveDate=ref(''),disposition=ref(''),gainAccount=ref(''),reverseReason=ref('')
let generation=0,alive=true
onBeforeUnmount(()=>{alive=false;generation++})
const positive=n=>Number.isInteger(n)&&n>0
const validDate=s=>typeof s==='string'&&/^\d{4}-\d{2}-\d{2}$/.test(s)
const same=(snapshot,run=generation)=>alive&&props.visible&&generation===run&&authority.same(snapshot)&&scope.value?.key===snapshot?.key
const valueText=v=>v==null?'待核':String(v)
const postingVerified=computed(()=>detail.value?.current.posting_status==='posted'||detail.value?.current.posting_status==='reversed')
const acknowledgedFacts=computed(()=>postingVerified.value&&detail.value.original_receipt.original_facts_available===true)
const unknown=computed(()=>!!attempt.value&&(!canResolveAttempt(attempt.value, attempt.value.state==='reserved' ? 'discard_not_recorded' : 'acknowledge_recorded')||(attempt.value.state==='reserved'&&!attempt.value.review)||(attempt.value.state==='committed'&&!acknowledgedFacts.value)))
const canPrepare=computed(()=>ready.value&&!loading.value&&!busy.value&&!attempt.value&&!detail.value&&scope.value?.writable&&same(scope.value)&&positive(props.row?.product_id)&&Number.isInteger(quantity.value)&&quantity.value>=0&&props.row?.quantity!=null&&quantity.value!==Number(props.row.quantity)&&validDate(date.value)&&reason.value.trim()&&
 (unitCost.value==null||(quantity.value>Number(props.row.quantity)&&Number.isFinite(unitCost.value)&&unitCost.value>=0)))
const dispositions=computed(()=>{const groups=enums.getValues('inventory_dispositions_by_direction'),n=Number(detail.value?.original_receipt?.delta),values=n>0?groups?.gain:n<0?groups?.loss:null;return Array.isArray(values)?values.map(value=>({value,label:enums.getLabel('inventory_disposition',value)})):[]})
const gainAccounts=computed(()=>{const values=enums.getValues('gain_account_codes');return Array.isArray(values)?values.map(value=>({value,label:value+' '+enums.getLabel('gain_account_codes',value)})):[]})
const canApprove=computed(()=>!busy.value&&scope.value?.writable&&same(scope.value)&&detail.value?.current.posting_status==='posted'&&detail.value.current.reversed===false&&detail.value?.current.approval_voucher_id===null&&validDate(approveDate.value)&&dispositions.value.some(i=>i.value===disposition.value)&&(disposition.value!=='gain'||gainAccounts.value.some(item=>item.value===gainAccount.value)))
const canReverse=computed(()=>!busy.value&&scope.value?.writable&&same(scope.value)&&detail.value?.current.posting_status==='posted'&&detail.value.current.reversed===false&&positive(detail.value?.original_receipt.adjustment_id)&&positive(detail.value?.original_receipt.transition_voucher_id)&&(!detail.value.current.approval_voucher_id||validDate(detail.value.current.approval_date))&&Boolean(reverseReason.value.trim()))
function clearApproval(){approveDate.value='';disposition.value='';gainAccount.value='';reverseReason.value=''}
function summary(a){const r=a?.review||a?.receipt?.original_receipt;if(!r)return[];return ['商品 #'+r.product_id+(r.product_name?' '+r.product_name:''),'实际日期 '+r.adjust_date,'实盘总量 '+valueText(r.quantity??r.target_quantity),...(r.reason?['原因 '+r.reason]:[]),...(r.adjustment_id?['原盘点单 #'+r.adjustment_id,'过渡凭证 #'+r.transition_voucher_id]:[])]}
function decodeDetail(result,productId,id){
 const envelope=decodeFields(result,{found:'boolean',original_receipt:'object',current:'object'},{label:'盘点原单'})
 const r=decodeFields(envelope.original_receipt,{product_id:'number',adjustment_id:'number',stock_move_id:'number',
  transition_voucher_id:'number',adjust_date:'string',delta:'string',direction:'string',amount:'string',
  original_facts_available:'boolean'},{label:'盘点原始回执'})
 const c=decodeFields(envelope.current,{quantity:'string',total_value:'string',average_cost:'string',reversed:'boolean',
  posting_status:'string'},{label:'盘点当前状态'})
 const decimal=v=>typeof v==='string'&&v.trim()!==''&&Number.isFinite(Number(v))
 const approvalPair=source=>'approval_voucher_id' in source&&'approval_date' in source&&
  ((source.approval_voucher_id===null&&source.approval_date===null)||(positive(source.approval_voucher_id)&&validDate(source.approval_date)))
 if(envelope.found!==true||r.product_id!==productId||r.adjustment_id!==id||!positive(r.stock_move_id)||!positive(r.transition_voucher_id)||
  !validDate(r.adjust_date)||!(r.direction==='gain'||r.direction==='loss')||!decimal(r.delta)||!decimal(r.amount)||
  !('target_quantity' in envelope.original_receipt)||!(envelope.original_receipt.target_quantity===null||decimal(envelope.original_receipt.target_quantity))||
  (r.original_facts_available&&envelope.original_receipt.target_quantity===null)||!approvalPair(envelope.original_receipt)||!approvalPair(envelope.current)||
  ![c.quantity,c.total_value,c.average_cost].every(decimal)||
  !(c.posting_status==='needs_review'||(c.posting_status==='posted'&&!c.reversed)||(c.posting_status==='reversed'&&c.reversed)))
  throw new DecodeError('盘点原单与当前状态尚未核实')
 return result
}
async function readDetail(productId,id,snapshot,run){
 try{
  const result=await products.readAdjustment(productId,id,snapshot.api)
  if(!same(snapshot,run))return false
  detail.value=decodeDetail(result,productId,id)
  return true
 }catch(error){
  if(same(snapshot,run)){detail.value=null;clearApproval()}
  throw error
 }
}
async function reload(reset=false){
 const snapshot=authority.capture(),run=++generation
 scope.value=snapshot;enums.fetchEnums();ready.value=false;loading.value=true;attempt.value=null;detail.value=null;error.value='';clearApproval()
 if(reset){quantity.value=null;date.value='';reason.value='';unitCost.value=null;lookupId.value=null}
 if(!snapshot.verified){error.value='当前账本或实际授权待核';loading.value=false;return}
 try{
  const result=await attempts.readAttempt(entry,snapshot.api)
  if(!same(snapshot,run))return
  if(!result||!('attempt' in result)||(result.attempt&&result.attempt.entry!==entry))throw Error('原次状态未核实')
  attempt.value=result.attempt
  const a=attempt.value,r=a?.receipt?.original_receipt
  if(a?.state==='committed'&&canResolveAttempt(a,'acknowledge_recorded')&&positive(r?.product_id)&&positive(r?.adjustment_id))await readDetail(r.product_id,r.adjustment_id,snapshot,run)
  if(same(snapshot,run))ready.value=true
 }catch(e){if(same(snapshot,run))error.value=e?.response?.data?.error?.message||'原盘点事实未核实，不另记一笔。请重读原次。'}
 finally{if(same(snapshot,run))loading.value=false}
}
watch([()=>props.visible,()=>props.row?.product_id],()=>{generation++;if(props.visible)reload(true)},{immediate:true,flush:'sync'})
watch(authority.key,()=>{generation++;attempt.value=null;detail.value=null;ready.value=false;scope.value=null;emit('update:visible',false)},{flush:'sync'})
async function lookup(){
 const snapshot=scope.value,run=generation
 if(!same(snapshot,run)||busy.value||attempt.value||!ready.value||!positive(lookupId.value)||!positive(props.row?.product_id))return
 busy.value=true;detail.value=null;clearApproval()
 try{await readDetail(props.row.product_id,lookupId.value,snapshot,run)}catch(e){if(same(snapshot,run))error.value=e?.response?.data?.error?.message||'原单未核实'}
 finally{if(alive)busy.value=false}
}
async function execute(snapshot,run,a,params){
 const result=await attempts.executeAttempt(entry,a.attempt_id,snapshot.api,params)
 if(!same(snapshot,run))return
 if(result.attempt?.attempt_id!==a.attempt_id)throw Error('原次回执不匹配')
 await reload()
 if(same(snapshot)&&acknowledgedFacts.value&&attempt.value?.attempt_id===a.attempt_id){emit('saved');ElMessage.success('已读取实际原盘点和过渡凭证；不会重复盘点')}
}
async function prepare(){
 const snapshot=scope.value,run=generation
 if(!canPrepare.value)return
 const facts={product_id:props.row.product_id,quantity:quantity.value,adjust_date:date.value,reason:reason.value.trim(),approved:false,...(unitCost.value==null?{}:{unit_cost:unitCost.value})}
 try{await ElMessageBox.confirm(['商品 '+props.row.product_name+' #'+facts.product_id,'实际盘点日 '+facts.adjust_date,'实际盘点总数 '+facts.quantity,'原因 '+facts.reason,...(facts.unit_cost==null?[]:['真实估值单价 '+facts.unit_cost]),'先登记到待处理盘点，实际审批另办；不建立第二笔。'].join('\n'),'确认盘点事实',{confirmButtonText:'确认此原次',cancelButtonText:'取消',type:'warning'})}catch{return}
 if(!same(snapshot,run)||!canPrepare.value||props.row.product_id!==facts.product_id||quantity.value!==facts.quantity||date.value!==facts.adjust_date||reason.value.trim()!==facts.reason||(unitCost.value??null)!==(facts.unit_cost??null))return
 busy.value=true
 try{const result=await attempts.prepareAttempt(entry,facts,snapshot.api);if(!same(snapshot,run))return;if(result.attempt?.entry!==entry)throw Error('原次未核实');attempt.value=result.attempt
 if(result.created===true&&attempt.value.scope_state==='current'&&!attempt.value.requires_reauthorization&&attempt.value.state==='reserved')await execute(snapshot,run,attempt.value,{})
 else await reload()
 }catch(e){if(same(snapshot,run)){await reload();if(same(snapshot)&&!detail.value)error.value='原次结果待核，请核对同一服务器原次，不另建。'}}
 finally{if(alive)busy.value=false}
}
async function retry(){
 const snapshot=scope.value,run=generation,a=attempt.value
 if(!same(snapshot,run)||busy.value||!snapshot.writable||unknown.value||a?.state!=='reserved'||isResolutionOnlyAttempt(a))return
 const params=await attemptReviewParameters(a,()=>same(snapshot,run)&&attempt.value===a,summary(a),'重新核对盘点原次')
 if(params===null||!same(snapshot,run)||busy.value||attempt.value!==a)return
 busy.value=true;try{await execute(snapshot,run,a,params)}catch{if(same(snapshot,run)){await reload();if(same(snapshot)&&!detail.value)error.value='原次结果待核，不另记。'}}finally{if(alive)busy.value=false}
}
async function finish(dispositionValue){
 const snapshot=scope.value,run=generation,a=attempt.value
 if(!same(snapshot,run)||busy.value||!snapshot.writable||unknown.value||!a||(dispositionValue==='acknowledge_recorded'&&(!detail.value||a.state!=='committed'))||(dispositionValue==='discard_not_recorded'&&a.state!=='reserved'))return
 try{await ElMessageBox.confirm(dispositionValue==='acknowledge_recorded'?'确认已读回原盘点，结束原次（不删除盘点记录）？':'仅放弃确实未入账的原次，已经入账必须保留。','确认原次结束',{confirmButtonText:'确认',cancelButtonText:'取消',type:'warning'})}catch{return}
 const params=await attemptReviewParameters(a,()=>same(snapshot,run)&&attempt.value===a,summary(a),'重新确认盘点原次',dispositionValue)
 if(params===null||!same(snapshot,run)||busy.value||attempt.value!==a)return
 busy.value=true;try{await attempts.finishAttempt(entry,a.attempt_id,dispositionValue,snapshot.api,params);if(same(snapshot,run))await reload(true)}catch{if(same(snapshot,run))await reload()}finally{if(alive)busy.value=false}
}
async function approve(){
 if(!canApprove.value)return
 const snapshot=scope.value,run=generation,r=detail.value.original_receipt
 const facts={adj_id:r.adjustment_id,disposition:disposition.value,approve_date:approveDate.value,...(disposition.value==='gain'?{gain_account_code:gainAccount.value}:{})}
 try{await ElMessageBox.confirm(['原盘点单 #'+facts.adj_id,'商品 #'+r.product_id,'实际批准日 '+facts.approve_date,'处置 '+dispositions.value.find(i=>i.value===facts.disposition).label,...(facts.gain_account_code?['批准科目 '+facts.gain_account_code]:[])].join('\n'),'审批这笔真实盘点',{confirmButtonText:'确认审批',cancelButtonText:'取消',type:'warning'})}catch{return}
 if(!same(snapshot,run)||!canApprove.value||detail.value.original_receipt.adjustment_id!==facts.adj_id||disposition.value!==facts.disposition||approveDate.value!==facts.approve_date||(facts.gain_account_code&&facts.gain_account_code!==gainAccount.value))return
 busy.value=true
 try{await products.approveAdjustment(r.product_id,facts,snapshot.api);if(!same(snapshot,run))return;await readDetail(r.product_id,facts.adj_id,snapshot,run)
  if(same(snapshot,run)&&detail.value?.current.posting_status==='posted'&&positive(detail.value.current.approval_voucher_id)){emit('saved');ElMessage.success('已读回实际审批凭证')}else if(same(snapshot,run))error.value='审批结果尚未核实，请读取原单。'
 }catch(e){if(same(snapshot,run)){try{await readDetail(r.product_id,facts.adj_id,snapshot,run)}catch{detail.value=null}if(same(snapshot,run))error.value='请核对实际原单是否已有审批凭证，不重复审批。'}}
 finally{if(alive)busy.value=false}
}
async function reverse(){
 if(!canReverse.value)return
 const snapshot=scope.value,run=generation,r=detail.value.original_receipt,current=detail.value.current,reason=reverseReason.value.trim()
 try{await ElMessageBox.confirm(['实际原盘点 #'+r.adjustment_id,'商品 #'+r.product_id,'实际原盘点日期 '+r.adjust_date,'过渡凭证 #'+r.transition_voucher_id,...(current.approval_voucher_id?['实际原审批凭证 #'+current.approval_voucher_id+'（实际批准日期 '+valueText(current.approval_date)+'；按原审批期间）']:[]),'真实冲回依据 '+reason,'仅冲回此真实原盘点；关期或原证据缺失服务拒绝。'].join('\n'),'确认冲回原盘点',{confirmButtonText:'确认此原单',cancelButtonText:'取消',type:'warning'})}catch{return}
 if(!same(snapshot,run)||!canReverse.value||detail.value?.original_receipt.adjustment_id!==r.adjustment_id||detail.value?.current.approval_voucher_id!==current.approval_voucher_id||reverseReason.value.trim()!==reason)return
 busy.value=true
 try{
  await products.reverseAdjustment(r.product_id,r.adjustment_id,reason,snapshot.api)
  if(!same(snapshot,run))return
  await readDetail(r.product_id,r.adjustment_id,snapshot,run)
  if(same(snapshot,run)&&detail.value?.current.posting_status==='reversed'&&detail.value.current.reversed===true){emit('saved');ElMessage.success('已读回此原盘点实际冲回状态')}
  else if(same(snapshot,run))error.value='冲回结果待核，不重复提交。'
 }catch(e){
  if(same(snapshot,run)){try{await readDetail(r.product_id,r.adjustment_id,snapshot,run)}catch{detail.value=null}
   if(same(snapshot,run))error.value=detail.value?.current.posting_status==='reversed'&&detail.value.current.reversed===true?'已读回此原盘点冲回事实，不重复执行。':'冲回结果或原期间待核；请重新读取原单后继续。'}
 }finally{if(alive)busy.value=false}
}
</script>
