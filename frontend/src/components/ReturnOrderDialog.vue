<template>
  <el-dialog :model-value="visible" :title="sale?'销售退货 / 原次核对':'采购退货 / 原次核对'" width="min(780px, calc(100vw - 28px))" :close-on-click-modal="false"
    @update:model-value="$emit('update:visible',$event)">
    <FlowGuidance title="只能从真实原单办理实际退货" check>退货不是另记退款或随意红冲。原单商品和实际退回数量由本人确认；系统核对累计可退、凭证及真实来源，银行不自动退款。若原次未核实，先查原次，不新建另一笔。</FlowGuidance>
    <el-alert v-if="loading" title="正在读取服务器保存的退货原次" type="info" :closable="false"/>
    <el-alert v-if="error" :title="error" type="warning" :closable="false" show-icon/>
    <template v-if="attempt">
      <el-alert v-if="!unknown && isResolutionOnlyAttempt(attempt)" :title="resolutionOnlyMessage(attempt)" type="warning" :closable="false"/>
      <el-alert v-if="unknown" title="原次需要核实；当前无法证明授权或执行结果，只可重新查询。" type="warning" :closable="false"/>
      <template v-else-if="attempt.state==='committed' && receipt">
        <h3>已登记原退货单 {{ receipt.return_no || '#'+receipt.return_id }}</h3>
        <p>真实原单 {{ receipt.current?.order_no || '#'+receipt.order_id }}；退货日期 {{ receipt.return_date }}；原次价税合计 {{ money(receipt.total_with_tax) }}。</p>
        <p>原次入账凭证：<router-link v-if="receipt.move_id" :to="{path:'/finance/books',query:{tab:'journal',move_id:receipt.move_id}}">查看原凭证 #{{receipt.move_id}}</router-link><span v-else>待核</span>。当前凭证状态：{{receipt.current?.posting_status_label || '待核'}}，{{receipt.current?.order_status_label || '原单状态待核'}}。</p>
        <p>历史已登记事实与当前可能的红冲分别展示，不因后续红冲而重新登记。</p>
      </template>
      <template v-else-if="attempt.review">
        <p>服务器原次：原单 {{ reviewOrder?.order_no || attempt.review.order_no || '#'+attempt.review.order_id }} · 退货日期 {{ attempt.review.return_date }}。</p>
        <p v-if="reviewOrder">{{sale?'客户':'供应商'}}：{{sale?reviewOrder.customer_name:reviewOrder.supplier_name}}；原单商品已重新读取。</p>
        <p v-if="attempt.review.original_order_total!=null">原订单记录金额：{{money(attempt.review.original_order_total)}}（不是本次退货额）。</p>
        <ul><li v-for="item in attempt.review.items" :key="item.product_id">{{ item.product_name || productName(item.product_id,reviewOrder) }}；退货数量 {{item.quantity}}<span v-if="item.original_quantity!=null">，原数量 {{item.original_quantity}}（非当前可退量）</span></li></ul>
        <p v-if="attempt.review.red_invoice_id">原次明确关联红字发票 #{{attempt.review.red_invoice_id}}</p>
        <p>退货原因：{{attempt.review.reason || (attempt.review.has_reason?'服务器保留原次真实原因':'未填写')}}</p>
        <p v-if="!isResolutionOnlyAttempt(attempt) && (attempt.requires_reauthorization || attempt.scope_state==='session_changed')">登录或授权已变化，请重新确认上面的原次事实。仅沿用原次身份，不产生新退货。</p>
      </template>
    </template>
    <template v-else-if="ready && order">
      <p>原单 {{order.order_no || '#'+order.id}} · {{sale?order.customer_name:order.supplier_name}} · 原业务日 {{String(order.business_date||'').slice(0,10)}}。</p>
      <p>表格显示原单明细数量，不冒充累计可退余量。服务器以真实历史核对并决定是否允许。</p>
      <el-table :data="itemGroups" row-key="product_id">
        <el-table-column prop="name" label="原单商品" min-width="130"/>
        <el-table-column label="原单各行数量" min-width="125"><template #default="{row}">{{row.quantities.join(' / ')}}</template></el-table-column>
        <el-table-column label="本次实退数量" width="160"><template #default="{row}"><el-input-number v-model="row.selected" :min="0" :precision="0" :step="1" :disabled="busy" placeholder="不退留空或0" /></template></el-table-column>
      </el-table>
      <el-form label-position="top">
        <el-form-item label="实际退货日期"><el-date-picker v-model="date" type="date" value-format="YYYY-MM-DD" placeholder="请选择真实退回日期" :disabled="busy"/></el-form-item>
        <el-form-item label="真实退货原因"><el-input v-model="reason" type="textarea" :maxlength="500" placeholder="例如原商品确实退回的原因" :disabled="busy"/></el-form-item>
        <el-form-item v-if="sale" label="已取得且确属本次退货的红字发票（可空）">
          <el-input-number v-model="redId" :min="1" :precision="0" placeholder="原件编号" :disabled="busy"/>
          <el-button size="small" :disabled="!Number.isInteger(redId)||busy" @click="readRed">读取红票及原蓝票核对</el-button>
          <p v-if="redVerified">已核实红票 #{{redVerified.id}} {{redVerified.invoice_no}} 对应本原销售单蓝票 #{{redVerified.related_original_invoice_id}}；实际可用性仍以服务门禁为准。</p>
        </el-form-item>
      </el-form>
    </template>
    <el-empty v-else-if="ready&&!order&&!attempt" description="已核实没有待处理退货原次；请返回对应真实订单办理新退货。"/>
    <template #footer>
      <el-button :disabled="busy" @click="$emit('update:visible',false)">关闭</el-button>
      <el-button size="small" :loading="loading" :disabled="busy" @click="reload">重新读取原次</el-button>
      <el-button v-if="!attempt&&order" type="primary" :loading="busy" :disabled="!canSubmit" @click="prepare">核对并登记实际退货</el-button>
      <template v-if="attempt&&!unknown">
        <el-button v-if="attempt.state==='reserved'" type="warning" :disabled="busy||!scope?.writable||!attempt.review" @click="finish('discard_not_recorded')">放弃确认未入账的原次</el-button>
        <el-button v-if="attempt.state==='reserved' && !isResolutionOnlyAttempt(attempt)" type="primary" :loading="busy" :disabled="!scope?.writable||!attempt.review" @click="retry">核对或重试原次</el-button>
        <el-button v-if="attempt.state==='committed'&&receipt" type="primary" :loading="busy" :disabled="!scope?.writable" @click="finish('acknowledge_recorded')">已核对原退货，结束本次</el-button>
      </template>
    </template>
  </el-dialog>
</template>

<script setup>
import {computed,ref,watch,onUnmounted} from 'vue'
import {ElMessage,ElMessageBox} from 'element-plus'
import orders from '../api/orders'
import invoices from '../api/invoices'
import attempts from '../api/businessAttempts'
import {createLedgerScope} from '../utils/ledgerScope'
import {attemptReviewParameters,canResolveAttempt,isResolutionOnlyAttempt,resolutionOnlyMessage} from '../utils/attemptReview'
import FlowGuidance from './FlowGuidance.vue'
import {formatMoney} from '../utils/format'
import {useEnumsStore} from '../stores/enums'
import {decodeEnumDomain} from '../composables/readResource'
const props=defineProps({visible:Boolean,orderType:{type:String,required:true},orderId:{type:Number,default:null}})
const emit=defineEmits(['update:visible','saved'])
const authority=createLedgerScope(),scope=ref(null),enums=useEnumsStore()
const sale=computed(()=>props.orderType==='sale'),entry=computed(()=>sale.value?'sale_return':'purchase_return')
const ready=ref(false),loading=ref(false),busy=ref(false),error=ref(''),attempt=ref(null),order=ref(null),reviewOrder=ref(null)
const itemGroups=ref([]),date=ref(''),reason=ref(''),redId=ref(null),redVerified=ref(null)
let generation=0,alive=true
onUnmounted(()=>{alive=false;generation++})
const same=(snapshot,run=generation)=>alive&&props.visible&&run===generation&&authority.same(snapshot)&&scope.value?.key===snapshot?.key
const unknown=computed(()=>Boolean(attempt.value&&(!canResolveAttempt(attempt.value, attempt.value.state==='reserved' ? 'discard_not_recorded' : 'acknowledge_recorded')||
  (attempt.value.state==='reserved'&&!attempt.value.review)||(attempt.value.state==='committed'&&!receipt.value))))
const receipt=computed(()=>{
 const r=attempt.value?.receipt
 return r&&Number.isInteger(r.return_id)&&r.return_id>0&&Number.isInteger(r.move_id)&&r.move_id>0&&Number.isInteger(r.order_id)&&r.current?r:null
})
const chosenItems=computed(()=>itemGroups.value.filter(row=>row.selected>0).map(row=>({product_id:row.product_id,quantity:row.selected})))
const canSubmit=computed(()=>ready.value&&!busy.value&&!loading.value&&!attempt.value&&order.value?.status==='completed'&&scope.value?.writable&&authority.same(scope.value)&&
  /^\d{4}-\d{2}-\d{2}$/.test(date.value)&&reason.value.trim()&&chosenItems.value.length>0&&
  itemGroups.value.every(row=>row.selected==null||(Number.isInteger(row.selected)&&row.selected>=0))&&
  (!sale.value||redId.value==null||redVerified.value?.id===redId.value))
const money=value=>value==null?'待核':formatMoney(value)
const productName=(id,doc)=>doc?.items?.find(row=>row.product_id===id)?.product_name||'原商品 #'+id
function groups(doc){
 const map=new Map()
 for(const row of doc.items){
  if(!Number.isInteger(row.product_id)||!Number.isInteger(row.quantity)||row.quantity<=0)throw new Error('原单商品或原数量尚未核实')
  if(!map.has(row.product_id))map.set(row.product_id,{product_id:row.product_id,name:row.product_name||'原商品 #'+row.product_id,quantities:[],selected:null})
  map.get(row.product_id).quantities.push(row.quantity)
 }
 return [...map.values()]
}
async function getOrder(id,snapshot){
 const row=await (sale.value?orders.getSale(id,snapshot.api):orders.getPurchase(id,snapshot.api))
 if(row?.id!==id||!Array.isArray(row.items))throw new Error('未核实原单详情')
 return row
}
async function reload(reset=false){
 const snapshot=authority.capture(),run=++generation
 scope.value=snapshot;loading.value=true;ready.value=false;attempt.value=null;reviewOrder.value=null;error.value=''
 if(reset){order.value=null;itemGroups.value=[];date.value='';reason.value='';redId.value=null;redVerified.value=null}
 if(!snapshot.verified){error.value='当前账套与登录授权尚未核实。';loading.value=false;return}
 try{
  const result=await attempts.readAttempt(entry.value,snapshot.api)
  if(!same(snapshot,run))return
  if(!result||!('attempt' in result))throw new Error('服务器没有返回确切原次状态')
  if(result.attempt&&result.attempt.entry!==entry.value)throw new Error('原次入口不匹配')
  attempt.value=result.attempt
  if(attempt.value&&canResolveAttempt(attempt.value,'discard_not_recorded')&&Number.isInteger(attempt.value.review?.order_id)){
   try{const doc=await getOrder(attempt.value.review.order_id,snapshot);if(same(snapshot,run))reviewOrder.value=doc}catch{/* 原次服务保留真实ID；无法读原单就用待核，不造名称 */}
  }else if(!attempt.value&&Number.isInteger(props.orderId)){
   const doc=await getOrder(props.orderId,snapshot)
   if(!same(snapshot,run))return
   order.value=doc;itemGroups.value=groups(doc);redVerified.value=null
  }
  if(same(snapshot,run))ready.value=true
 }catch(e){if(same(snapshot,run)){error.value=e?.response?.data?.error?.message||'原次未核实，请重新读取；不可另记退货。';ready.value=false}}
 finally{if(same(snapshot,run))loading.value=false}
}
watch([()=>props.visible,()=>props.orderId,()=>props.orderType],()=>{generation++;if(props.visible)reload(true)},{immediate:true})
watch(authority.key,()=>{generation++;attempt.value=null;order.value=null;reviewOrder.value=null;ready.value=false;scope.value=null;emit('update:visible',false)},{flush:'sync'})
watch(redId,()=>{redVerified.value=null})
async function readReturnOriginal(id,snapshot,saleLink,orderId){
 const original=await invoices.getInvoice(id,snapshot.api)
 if(original?.id!==id||original.is_red_invoice!==false||original.related_order_type!==saleLink||original.related_order_id!==orderId)
   throw new Error('红票原蓝票与本原销售单未核实为同一来源')
 return original
}
async function readRed(){
 const snapshot=scope.value,id=redId.value,run=generation
 if(!same(snapshot,run)||!sale.value||!Number.isInteger(id)||busy.value)return
 busy.value=true;redVerified.value=null
 try{
  // The source link is the business entity type, not the UI order-kind tab.
  // Check the actual server vocabulary; do not use a position or infer a type.
  await enums.fetchEnums(true)
  if(!same(snapshot,run)||redId.value!==id)return
  const {values}=decodeEnumDomain(enums.enums,'invoice_link_order_types')
  const saleLink=values.find(value=>value==='sale_order')
  if(!enums.loaded||enums.loadedAccountId!==snapshot.key||!saleLink)throw new Error('销售原单关系类型未核实')
  const {values:reviewStatuses}=decodeEnumDomain(enums.enums,'invoice_review_status')
  const red=await invoices.getInvoice(id,snapshot.api)
  if(!same(snapshot,run)||redId.value!==id)return
  // NULL is the explicit legacy review fact, not missing data. A known
  // pending (or newly added but not resolved) status cannot authorize a return.
  const review=red?.review_status
  const reviewAllowsReturn=review===null||(reviewStatuses.includes(review)&&
    (review==='not_required'||review==='confirmed'))
  if(red?.id!==id||red.is_red_invoice!==true||red.change_type!=='return'||red.booked_date!==null||!reviewAllowsReturn||!Number.isInteger(red.related_original_invoice_id)||red.related_original_invoice_id<=0)
    throw new Error('不是可核实的未入账实际退货红票')
  await readReturnOriginal(red.related_original_invoice_id,snapshot,saleLink,order.value?.id)
  if(!same(snapshot,run)||redId.value!==id)return
  redVerified.value=red
 }catch(e){if(same(snapshot,run)&&redId.value===id)error.value=e?.response?.data?.error?.message||e.message||'红票来源待核'}
 finally{if(alive)busy.value=false}
}
function summary(a){
 const r=a?.review||a?.receipt
 if(!r)return []
 return ['原单 '+(reviewOrder.value?.order_no||r.order_no||r.order_id),'实际退货日期 '+r.return_date,
  ...(r.items||[]).map(item=>(item.product_name||productName(item.product_id,reviewOrder.value))+' × '+item.quantity),
  ...(r.red_invoice_id?['红字发票 #'+r.red_invoice_id]:[]),...(r.reason?['原因 '+r.reason]:[]),
  ...(r.return_id?['退货原单 #'+r.return_id+' 凭证 #'+r.move_id]:[])]
}
async function prepare(){
 const snapshot=scope.value,run=generation
 if(!canSubmit.value||!same(snapshot,run))return
 const facts={order_id:order.value.id,return_date:date.value,reason:reason.value.trim(),items:chosenItems.value,
   ...(sale.value&&redId.value!=null?{red_invoice_id:redId.value}:{})}
 try{
  await ElMessageBox.confirm(['原单 '+(order.value.order_no||order.value.id),'实际退货日期 '+facts.return_date,
    ...facts.items.map(item=>productName(item.product_id,order.value)+' × '+item.quantity),'原因 '+facts.reason,
    ...(facts.red_invoice_id?['明确原红票 #'+facts.red_invoice_id]:[]),'一次退货原次持久保留；只请求实际退货，不自动退款。'].join('\n'),
    '确认实际退货事实',{confirmButtonText:'确认登记',cancelButtonText:'取消',type:'warning'})
 }catch{return}
 if(!same(snapshot,run)||!canSubmit.value||JSON.stringify(facts.items)!==JSON.stringify(chosenItems.value)||date.value!==facts.return_date||reason.value.trim()!==facts.reason||
    (facts.red_invoice_id??null)!==(sale.value?redId.value??null:null))return
 busy.value=true
 try{
  const result=await attempts.prepareAttempt(entry.value,facts,snapshot.api)
  if(!same(snapshot,run))return
  if(!result.attempt||result.attempt.entry!==entry.value)throw new Error('待处理原次尚未核实')
  attempt.value=result.attempt
  if(result.created===true&&attempt.value.state==='reserved'&&!attempt.value.requires_reauthorization&&attempt.value.scope_state==='current'){
    await execute(snapshot,run,attempt.value,{})
  }else await reload()
 }catch(e){if(same(snapshot,run)){error.value=e?.response?.data?.error?.message||'登记结果待核，重新读取原次，不另记退货。';await reload()}}
 finally{if(alive)busy.value=false}
}
async function execute(snapshot,run,a,params){
  const result=await attempts.executeAttempt(entry.value,a.attempt_id,snapshot.api,params)
  if(!same(snapshot,run))return
  if(result.attempt?.attempt_id!==a.attempt_id)throw new Error('原次回执不一致')
  attempt.value=result.attempt
  await reload()
  if(!alive||!props.visible||!authority.same(snapshot))return
  if(receipt.value&&attempt.value?.attempt_id===a.attempt_id){
    emit('saved')
    ElMessage.success('已读取同一原退货单与原凭证；不会重复登记。')
  }else ElMessage.warning('原次仍待核，请重新读取原次。')
}
async function retry(){
 const snapshot=scope.value,run=generation,a=attempt.value
 if(!same(snapshot,run)||!snapshot.writable||busy.value||unknown.value||a?.state!=='reserved'||isResolutionOnlyAttempt(a))return
 const params=await attemptReviewParameters(a,()=>same(snapshot,run)&&attempt.value===a,summary(a),'重新核对退货原次')
 if(params===null||!same(snapshot,run)||busy.value||attempt.value!==a)return
 busy.value=true
 try{await execute(snapshot,run,a,params)}
 catch(e){if(same(snapshot,run)){error.value=e?.response?.data?.error?.message||'原次结果待核';await reload()}}
 finally{if(alive)busy.value=false}
}
async function finish(disposition){
 const snapshot=scope.value,run=generation,a=attempt.value
 if(!same(snapshot,run)||!snapshot.writable||busy.value||unknown.value||!a)return
 if(disposition==='acknowledge_recorded'&&(!receipt.value||a.state!=='committed'))return
 if(disposition==='discard_not_recorded'&&a.state!=='reserved')return
 try{await ElMessageBox.confirm(disposition==='acknowledge_recorded'?'已核对原退货及原凭证，结束本次？':'请确认只放弃未入账的原次。若已经入账，服务将保留原次与回执。','核对原次',{confirmButtonText:'确认',cancelButtonText:'取消',type:'warning'})}catch{return}
 const params=await attemptReviewParameters(a,()=>same(snapshot,run)&&attempt.value===a,summary(a),'重新确认退货原次',disposition)
 if(params===null||!same(snapshot,run)||busy.value||attempt.value!==a)return
 busy.value=true
 try{await attempts.finishAttempt(entry.value,a.attempt_id,disposition,snapshot.api,params);if(same(snapshot,run))await reload(true)}
 catch(e){if(same(snapshot,run)){error.value=e?.response?.data?.error?.message||'原次尚不能安全结束，请核对';await reload()}}
 finally{if(alive)busy.value=false}
}
</script>
