<template>
  <el-dialog
    :model-value="modelValue"
    @update:model-value="$emit('update:modelValue', $event)"
    @close="close"
    :close-on-click-modal="false"
    title="红字发票录入"
    width="1100px"
  >
    <FlowGuidance data-testid="red-invoice-next" title="选原蓝票，再核对发生了什么" check>
      实物退货、仅金额折让、开票错误是不同业务；核对变更类型、发生日期和金额后，按实际需要选择底部操作。
    </FlowGuidance>
    <el-form v-if="!registered" label-width="110px">
      <el-form-item label="原蓝票" required>
        <el-select
          v-model="form.original_invoice_id"
          filterable
          clearable
          :loading="loadingOptions"
          placeholder="选择要红冲的原蓝票"
          style="width: 100%"
          @change="loadOriginal"
        >
          <el-option
            v-for="inv in originalOptions"
            :key="inv.id"
            :label="`${inv.invoice_no}｜${inv.counterparty_name}｜¥${formatMoney(inv.amount_with_tax)}`"
            :value="inv.id"
          />
        </el-select>
      </el-form-item>
      <el-form-item label="变更类型" required>
        <el-select v-model="form.change_type" style="width: 100%" @change="applyTypeDefaults">
          <el-option label="实物退货" value="return" />
          <el-option label="销售/采购折让（仅金额，不退货）" value="allowance" />
          <el-option label="开票错误（撤销错误凭证）" value="correction" />
        </el-select>
      </el-form-item>
      <el-form-item label="红票号码" required>
        <el-input v-model="form.invoice_no" placeholder="请输入红字发票号码" />
      </el-form-item>
      <el-form-item label="红票开具日期" required>
        <el-date-picker
          v-model="form.issue_date"
          type="date"
          value-format="YYYY-MM-DD"
          placeholder="红票上的开票日期"
          style="width: 100%"
        />
      </el-form-item>
      <el-form-item label="实际发生日期" :required="form.change_type !== 'correction'">
        <el-date-picker
          v-model="form.change_date"
          type="date"
          value-format="YYYY-MM-DD"
          placeholder="实际退货/折让发生日期"
          style="width: 100%"
        />
      </el-form-item>
      <el-form-item label="原因">
        <el-input v-model="form.reason" type="textarea" placeholder="红冲或折让原因" />
      </el-form-item>
    </el-form>

    <el-alert
      v-if="originalInvoice"
      type="info"
      :closable="false"
      show-icon
      class="red-summary"
    >
      <div>
        原票 {{ originalInvoice.invoice_no }}：已入账红冲
        {{ factMoney(originalInvoice.red_applied_with_tax) }}，未红冲
        {{ factMoney(originalInvoice.remaining_with_tax) }}
        <span v-if="originalInvoice.red_pending_count">
          ；另有 {{ originalInvoice.red_pending_count }} 张草稿红票不计入已红冲
        </span>
      </div>
    </el-alert>

    <el-table
      v-if="originalInvoice&&!registered"
      :data="lineRows"
      border
      size="small"
      class="red-lines"
    >
      <el-table-column width="46" align="center">
        <template #header>
          <el-checkbox
            :model-value="allSelected"
            :indeterminate="someSelected"
            @change="toggleAll"
          />
        </template>
        <template #default="{ row }">
          <el-checkbox v-model="row.selected" @change="onSelect(row)" />
        </template>
      </el-table-column>
      <el-table-column label="行号" width="56" align="center">
        <template #default="{ $index }">{{ $index + 1 }}</template>
      </el-table-column>
      <el-table-column label="商品" min-width="140">
        <template #default="{ row }">{{ row.product_name || `商品#${row.product_id}` }}</template>
      </el-table-column>
      <el-table-column label="原数量" width="76" align="right">
        <template #default="{ row }">{{ row.original_quantity }}</template>
      </el-table-column>
      <el-table-column label="已红冲" width="150" align="right">
        <template #default="{ row }">
          {{ row.applied_quantity??'待核' }} 件 / {{ factMoney(row.applied_with_tax) }}
        </template>
      </el-table-column>
      <el-table-column label="剩余可冲" width="150" align="right">
        <template #default="{ row }">
          {{ row.remaining_quantity??'待核' }} 件 / {{ factMoney(row.remaining_with_tax) }}
        </template>
      </el-table-column>
      <el-table-column label="红冲数量" width="105">
        <template #default="{ row }">
          <el-input
            v-model.number="row.quantity"
            :disabled="row.selected !== true || form.change_type === 'allowance'"
            size="small"
          />
        </template>
      </el-table-column>
      <el-table-column label="不含税金额" width="125">
        <template #default="{ row }">
          <el-input
            v-model.number="row.amount_without_tax"
            :disabled="row.selected !== true"
            size="small"
            placeholder="负数"
          />
        </template>
      </el-table-column>
      <el-table-column label="税额" width="115">
        <template #default="{ row }">
          <el-input
            v-model.number="row.tax_amount"
            :disabled="row.selected !== true"
            size="small"
            placeholder="负数或0"
          />
        </template>
      </el-table-column>
      <el-table-column label="含税金额" width="125">
        <template #default="{ row }">
          <el-input
            v-model.number="row.amount_with_tax"
            :disabled="row.selected !== true"
            size="small"
            placeholder="负数"
          />
        </template>
      </el-table-column>
    </el-table>

    <el-alert v-if="!registered&&lineWarning" type="warning" :closable="false" show-icon class="red-warning">
      {{ lineWarning }}
    </el-alert>
    <el-alert v-if="pendingMessage" type="error" :closable="false" show-icon class="red-warning">
      待处理，尚未入账：{{ pendingMessage }}
    </el-alert>

    <section v-if="registered">
      <h3>已读取实际红票 {{registered.invoice_no}}（#{{registered.id}}）</h3>
      <p>原蓝票 {{originalInvoice?.invoice_no||'待核'}}（#{{registered.related_original_invoice_id}}），开票日期 {{registered.issue_date}}，实际变更日期 {{registered.change_date||'待核'}}，价税合计 {{factMoney(registered.amount_with_tax)}}。</p>
      <p v-if="registered.booked_date">实际已入账日期 {{registered.booked_date}}；只读原票，不再重复登记或冲红。</p>
      <p v-else>当前原件仅已登记，尚未入账。实际收付款必须另行核实；此按钮不会擅自作退款。</p>
      <el-table :data="registered.items||[]" size="small"><el-table-column prop="product_name" label="原票商品"/><el-table-column prop="original_invoice_item_id" label="原蓝票行"/><el-table-column prop="quantity" label="实际红票数量"/><el-table-column prop="amount_with_tax" label="实际红票含税金额"/></el-table>
      <section v-if="needsCertifiedReview">
        <p>已认证进项原票：先核实实际认证、未申报状态与原票行，再单独办理税务复核。其他待核原因仍须按原业务处理，本次不冲红、不退款。</p>
        <el-input v-model="reviewBasis" type="textarea" maxlength="500" placeholder="填写实际核对的认证、原票与税务状态依据"/>
        <el-button :loading="saving" :disabled="!canReview" @click="reviewRegistered">人工核对并确认税务依据</el-button>
      </section>
      <p v-else-if="registered.review_status==='confirmed'&&registered.review_reason">实际复核依据：{{registered.review_reason}}</p>
      <el-input v-if="!registered.booked_date" v-model="reverseReason" type="textarea" placeholder="实际冲红依据，不填写则不能执行"/>
      <el-button :disabled="saving" @click="refreshRegistered">重新读取原红票及蓝票</el-button>
    </section>
    <section v-else><p>若上次原件可能已登记，输入真实已登记红票ID核对；不会再创建。</p><el-input-number v-model="resumeId" :min="1" :precision="0" placeholder="实际红票编号"/><el-button :disabled="saving||!Number.isInteger(resumeId)" @click="resume">读取已登记红票</el-button></section>
    <template #footer>
      <span class="dialog-footer">
        <el-button @click="close">取消</el-button>
        <el-button v-if="!registered" :loading="saving" :disabled="!canRegister" @click="save">仅登记实际红票（不入账）</el-button>
        <el-button v-else-if="!registered.booked_date" type="danger" :loading="saving" :disabled="!canReverse" @click="reverseRegistered">核对并冲红这张已登记红票</el-button>
      </span>
    </template>
  </el-dialog>
</template>

<script setup>
import FlowGuidance from '../FlowGuidance.vue'
import { ref, reactive, computed, watch } from 'vue'
import {createLedgerScope} from '../../utils/ledgerScope'
import {readAllPages} from '../../composables/readAllPages'
import {decodeFields,DecodeError,decodeEnumDomain} from '../../composables/readResource'
import {useEnumsStore} from '../../stores/enums'
import { ElMessage,ElMessageBox } from 'element-plus'
import invoicesApi from '../../api/invoices'
import { handleError } from '../../utils/errorHandler'
import { formatMoney } from '../../utils/format'

const props = defineProps({
  modelValue: { type: Boolean, required: true },
  invoice: { type: Object, default: null }
})
const emit = defineEmits(['update:modelValue', 'saved'])

const loadingOptions = ref(false)
const originalOptions = ref([])
const originalInvoice = ref(null)
const lineRows = ref([])
const saving = ref(false)
const pendingMessage=ref('')
const authority=createLedgerScope(),enums=useEnumsStore(),registered=ref(null),resumeId=ref(null),reverseReason=ref(''),reviewBasis=ref(''),registrationUnknown=ref(false)
let scope=null,generation=0,detailGeneration=0,registeredExpectation=null
const valid=()=>props.modelValue&&scope?.verified&&authority.same(scope)
const writable=()=>valid()&&scope.writable
const factMoney=value=>value==null?'待核':'¥'+formatMoney(value)
const validId=id=>Number.isSafeInteger(id)&&id>0
const wireAmount=value=>(typeof value==='number'||(typeof value==='string'&&value.trim()!==''))&&Number.isFinite(Number(value))
function enumValues(domain){
  if(!enums.loaded||enums.loadedAccountId!==authority.key())return null
  try{return decodeEnumDomain(enums.enums,domain).values}catch{return null}
}
// This dialog has posting semantics for these two directions only. Membership
// in the live vocabulary is necessary, but not permission for a future branch.
const directionKnown=value=>enumValues('invoice_direction')?.includes(value)===true&&
  (value==='in'||value==='out')
function reviewKnown(value){
  const values=enumValues('invoice_review_status')
  return values!==null&&(value===null||values.includes(value))
}
// A recognised status is information, not automatically permission to post.
// Keep the existing cleared-review policy even if the server adds a new status.
const reviewAllowsReversal=value=>reviewKnown(value)&&(value===null||value==='not_required'||value==='confirmed')
const enumDomainsReady=()=>enumValues('invoice_direction')!==null&&enumValues('invoice_review_status')!==null
function readBlueOptions(items){
  for(const row of items){
    decodeFields(row,{id:'number',is_red_invoice:'boolean',items:'array'},{label:'原票列表'})
    if(!validId(row.id))throw new DecodeError('原票编号待核')
    if(row.is_red_invoice===false){
      decodeFields(row,{invoice_no:'string',counterparty_name:'string'},{label:'原蓝票列表'})
      if(!row.invoice_no.trim()||![null,'none','partial','full'].includes(row.red_status)||!wireAmount(row.amount_with_tax))
        throw new DecodeError('原蓝票状态或票面待核')
    }
  }
  return items.filter(row=>row.is_red_invoice===false&&row.red_status!=='full'&&row.items.length>0)
}
function readBlueDetail(raw,id){
  const row=decodeFields(raw,{id:'number',is_red_invoice:'boolean',invoice_no:'string',direction:'string',
    invoice_type:'string',counterparty_name:'string',items:'array'},{label:'原蓝票详情'})
  if(row.id!==id||row.is_red_invoice!==false||!row.invoice_no.trim()||!directionKnown(row.direction))
    throw new DecodeError('原蓝票身份待核')
  const seen=new Set()
  for(const item of row.items){
    if(!validId(item?.id)||!validId(item.product_id)||seen.has(item.id)||!Number.isInteger(item.quantity)||item.quantity<=0)
      throw new DecodeError('原蓝票明细编号或数量待核')
    seen.add(item.id)
  }
  return raw
}
const canRegister=computed(()=>writable()&&enumDomainsReady()&&directionKnown(originalInvoice.value?.direction)&&!saving.value&&!registered.value&&!registrationUnknown.value&&originalInvoice.value?.id===form.original_invoice_id&&(!lineWarning.value||lineWarning.value.startsWith('采购折让'))&&Boolean(form.change_type)&&Boolean(form.reason.trim()))
const needsCertifiedReview=computed(()=>registered.value?.is_red_invoice===true&&registered.value.booked_date===null&&registered.value.review_status==='pending'&&originalInvoice.value?.id===registered.value.related_original_invoice_id&&originalInvoice.value.direction==='in'&&originalInvoice.value.certification_status==='certified'&&Array.isArray(registered.value.items)&&registered.value.items.length>0&&registered.value.items.every(line=>Number.isInteger(line.original_invoice_item_id)&&originalInvoice.value.items?.some(original=>original.id===line.original_invoice_item_id&&original.product_id===line.product_id)))
const canReview=computed(()=>writable()&&directionKnown(originalInvoice.value?.direction)&&reviewKnown('pending')&&reviewKnown('confirmed')&&!saving.value&&needsCertifiedReview.value&&Boolean(reviewBasis.value.trim()))
const canReverse=computed(()=>writable()&&!saving.value&&registered.value?.is_red_invoice===true&&registered.value.booked_date===null&&directionKnown(registered.value.direction)&&reviewAllowsReversal(registered.value.review_status)&&originalInvoice.value?.id===registered.value.related_original_invoice_id&&Boolean(reverseReason.value.trim()))
watch(authority.key,()=>{generation++;scope=null;registeredExpectation=null;reviewBasis.value='';registered.value=null;originalInvoice.value=null;originalOptions.value=[];lineRows.value=[];emit('update:modelValue',false)},{flush:'sync'})

const form = reactive({
  original_invoice_id: null,
  change_type: '',
  invoice_no: '',
  issue_date: '',
  change_date: '',
  reason: ''
})

const selectedRows = computed(() => lineRows.value.filter(row => row.selected))
const allSelected = computed(() =>
  lineRows.value.length > 0 && selectedRows.value.length === lineRows.value.length
)
const someSelected = computed(() =>
  selectedRows.value.length > 0 && selectedRows.value.length < lineRows.value.length
)
const lineWarning = computed(() => {
  if (!originalInvoice.value) return ''
  const selected = selectedRows.value
  if (!selected.length) return '请选择至少一条原票行'
  if(selected.some(row=>!row.verified||row.amount_without_tax==null||row.tax_amount==null||row.amount_with_tax==null||row.quantity==null))return '原行或可冲余额、实际票面字段尚未核实'
  if (form.change_type !== 'allowance' && selected.some(row => Number(row.quantity) <= 0)) {
    return '实物退货/开票错误的红冲数量必须大于 0'
  }
  if (form.change_type === 'allowance' && selected.some(row => Number(row.quantity) !== 0)) {
    return '折让不退货，红冲数量必须为 0'
  }
  if (selected.some(row => row.tax_amount === '' || row.tax_amount === null || row.tax_amount === undefined)) {
    return '每行税额必须填写，零税额请明确填 0'
  }
  if (selected.some(row => Math.abs(
    Number(row.amount_without_tax || 0) + Number(row.tax_amount || 0)
    - Number(row.amount_with_tax || 0)) > 0.01)) {
    return '每行不含税 + 税额必须等于含税金额'
  }
  if (originalInvoice.value.direction === 'in' && form.change_type === 'allowance'
      && selected.some(row => Math.abs(Number(row.amount_without_tax || 0)) > 0.005)) {
    return '采购折让含不含税净额：保存后为待处理，不会自动入账'
  }
  return ''
})

watch(()=>props.modelValue,async visible=>{
  ++generation
  if(!visible)return
  scope=authority.capture();reset()
  const run=generation
  if(!valid())return
  if(props.invoice?.is_red_invoice===true){resumeId.value=props.invoice.id;await resume();return}
  await loadOptions()
  if(valid()&&generation===run&&props.invoice?.id){form.original_invoice_id=props.invoice.id;await loadOriginal(props.invoice.id)}
},{immediate:true})
function reset(){
  registeredExpectation=null
  originalInvoice.value=null;lineRows.value=[];pendingMessage.value='';registered.value=null;resumeId.value=null;reverseReason.value='';reviewBasis.value='';registrationUnknown.value=false
  form.original_invoice_id=null;form.change_type='';form.invoice_no='';form.issue_date='';form.change_date='';form.reason=''
}
async function loadOptions(){
  const snapshot=scope,run=generation
  loadingOptions.value=true;originalOptions.value=[]
  try{
    const items=await readAllPages(params=>invoicesApi.getInvoices(params,snapshot.api),{},()=>valid()&&scope===snapshot&&generation===run)
    if(!valid()||scope!==snapshot||generation!==run)return
    originalOptions.value=readBlueOptions(items)
  }catch(e){if(valid()&&scope===snapshot&&generation===run)handleError(e,{defaultMsg:'原蓝票完整列表未核实'})}
  finally{if(valid()&&scope===snapshot&&generation===run)loadingOptions.value=false}
}
async function loadOriginal(id){
  const snapshot=scope,run=++detailGeneration
  originalInvoice.value=null;lineRows.value=[]
  if(!id||!valid())return
  try{
    await enums.fetchEnums(enums.loaded&&!enumDomainsReady())
    if(!valid()||scope!==snapshot||run!==detailGeneration||form.original_invoice_id!==id)return
    if(!enumDomainsReady())throw new DecodeError('发票方向或复核状态选项未核实')
    const response=await invoicesApi.getInvoice(id,snapshot.api)
    if(!valid()||scope!==snapshot||run!==detailGeneration||form.original_invoice_id!==id)return
    const actual=readBlueDetail(response,id)
    const lines=actual.items.map(buildLine)
    originalInvoice.value=actual
    lineRows.value=lines;pendingMessage.value=''
  }catch(e){if(valid()&&scope===snapshot&&run===detailGeneration)handleError(e,{defaultMsg:'加载原票明细失败'})}
}
function buildLine(item) {
  const row = {
    selected: false,
    original_invoice_item_id: item.id,
    product_id: item.product_id,
    product_name: item.product_name,
    original_quantity: item.quantity,
    applied_quantity:item.red_applied_quantity,
    applied_with_tax:item.red_applied_with_tax,
    remaining_quantity:item.remaining_quantity,
    remaining_without_tax:item.remaining_without_tax,
    remaining_tax:item.remaining_tax,
    remaining_with_tax:item.remaining_with_tax,
    verified:[item.remaining_quantity,item.remaining_without_tax,item.remaining_tax,item.remaining_with_tax,item.unit_price,item.tax_rate].every(wireAmount),
    quantity: 0,
    amount_without_tax: 0,
    tax_amount: 0,
    amount_with_tax: 0,
  }
  applyDefaults(row)
  return row
}

function applyDefaults(row) {
  if(!row.verified||!form.change_type){row.quantity=null;row.amount_without_tax=null;row.tax_amount=null;row.amount_with_tax=null;return}
  if (form.change_type === 'allowance') {
    row.quantity = 0
  } else {
    row.quantity = Number(row.remaining_quantity)
  }
  row.amount_without_tax = Number((-Number(row.remaining_without_tax)).toFixed(2))
  row.tax_amount = Number((-Number(row.remaining_tax)).toFixed(2))
  row.amount_with_tax = Number((-Number(row.remaining_with_tax)).toFixed(2))
}

function onSelect(row) {
  if (row.selected) applyDefaults(row)
}

function toggleAll(value) {
  lineRows.value.forEach(row => {
    row.selected = value
    if (value) applyDefaults(row)
  })
}

function applyTypeDefaults() {
  lineRows.value.forEach(row => {
    if (row.selected) applyDefaults(row)
  })
}

function buildPayload() {
  if (!form.original_invoice_id||!originalInvoice.value||!form.change_type||!form.reason.trim()) {
    ElMessage.warning('请选择原蓝票')
    return null
  }
  if (!form.invoice_no.trim()) {
    ElMessage.warning('请填写红票号码')
    return null
  }
  if (!form.issue_date) {
    ElMessage.warning('请填写红票开具日期')
    return null
  }
  if (form.change_type !== 'correction' && !form.change_date) {
    ElMessage.warning('请填写实际退货/折让日期')
    return null
  }
  const rows = selectedRows.value
  if (!rows.length) {
    ElMessage.warning('请选择至少一条原票行')
    return null
  }
  if (lineWarning.value && !lineWarning.value.startsWith('采购折让')) {
    ElMessage.warning(lineWarning.value)
    return null
  }
  const items = rows.map(row => ({
    product_id: row.product_id,
    quantity: form.change_type === 'allowance' ? 0 : Number(row.quantity),
    unit_price: String(originalInvoice.value.items.find(it => it.id===row.original_invoice_item_id).unit_price),
    tax_rate: String(originalInvoice.value.items.find(it => it.id===row.original_invoice_item_id).tax_rate),
    amount_without_tax: String(Number(row.amount_without_tax || 0).toFixed(2)),
    tax_amount: String(Number(row.tax_amount || 0).toFixed(2)),
    amount_with_tax: String(Number(row.amount_with_tax || 0).toFixed(2)),
    original_invoice_item_id: row.original_invoice_item_id,
  }))
  const net = items.reduce((sum, item) => sum + Number(item.amount_without_tax), 0)
  const tax = items.reduce((sum, item) => sum + Number(item.tax_amount), 0)
  const gross = items.reduce((sum, item) => sum + Number(item.amount_with_tax), 0)
  return {
    invoice_no: form.invoice_no.trim(),
    direction: originalInvoice.value.direction,
    invoice_type: originalInvoice.value.invoice_type,
    amount_with_tax: gross.toFixed(2),
    tax_amount: tax.toFixed(2),
    tax_rate: null,
    counterparty_name: originalInvoice.value.counterparty_name,
    seller_name: originalInvoice.value.seller_name || '',
    buyer_name: originalInvoice.value.buyer_name || '',
    issue_date: form.issue_date,
    is_red_invoice: true,
    related_original_invoice_id: form.original_invoice_id,
    change_type: form.change_type,
    change_date: form.change_date || undefined,
    notes: form.reason || '',
    items,
  }
}

async function readRegisteredOriginal(actual,snapshot){
  const response=await invoicesApi.getInvoice(actual.related_original_invoice_id,snapshot.api)
  const blue=readBlueDetail(response,actual.related_original_invoice_id)
  if(blue.direction!==actual.direction)throw Error('已登记红票的原蓝票未核实')
  return blue
}
async function readRegistered(id,snapshot,expected=null){
 const run=generation
 const current=()=>valid()&&scope===snapshot&&generation===run
 if(!current())return false
 // The requested identifier remains available for an explicit read-only retry.
 resumeId.value=id;registrationUnknown.value=true
 // A read-only retry of the same ID must retain the already known original pair.
 const exact=expected?{id,invoice_no:expected.invoice_no,related_original_invoice_id:expected.related_original_invoice_id}
  :registeredExpectation?.id===id?registeredExpectation:null
 registeredExpectation=exact
 try{
  await enums.fetchEnums(enums.loaded&&!enumDomainsReady())
  if(!current())return false
  if(!enumDomainsReady())throw new DecodeError('发票方向或复核状态选项未核实')
  const actual=await invoicesApi.getInvoice(id,snapshot.api)
  if(!current())return false
  if(actual?.id!==id||!validId(id)||actual.is_red_invoice!==true||typeof actual.invoice_no!=='string'||!actual.invoice_no.trim()||!directionKnown(actual.direction)||!reviewKnown(actual.review_status)||!(actual.booked_date===null||(typeof actual.booked_date==='string'&&Number.isFinite(Date.parse(actual.booked_date))))||!Array.isArray(actual.items)||!validId(actual.related_original_invoice_id))throw Error('已登记实际红票及原蓝票关系未核实')
  if(exact&&(actual.invoice_no!==exact.invoice_no||actual.related_original_invoice_id!==exact.related_original_invoice_id))throw Error('读取记录与已核对原件关系不一致')
  const blue=await readRegisteredOriginal(actual,snapshot)
  if(!current())return false
  if(registered.value?.id!==actual.id||actual.review_status==='confirmed')reviewBasis.value=''
  registeredExpectation={id,invoice_no:actual.invoice_no,related_original_invoice_id:actual.related_original_invoice_id}
  registered.value=actual;registrationUnknown.value=false;originalInvoice.value=blue;form.original_invoice_id=blue.id;resumeId.value=actual.id
  pendingMessage.value=actual.review_status==='pending'?(actual.review_reason||'原票登记后仍待核对'):''
  return true
 }catch(error){
  if(current()){
   // A failed refresh proves neither the old state nor the requested relationship.
   // Do not leave a previously displayed document available for another write.
   registered.value=null;originalInvoice.value=null;lineRows.value=[]
   reviewBasis.value='';reverseReason.value=''
  }
  throw error
 }
}
async function resume(){
 const snapshot=scope,id=resumeId.value
 if(!valid()||saving.value||!Number.isInteger(id)||id<=0)return
 saving.value=true
 try{await readRegistered(id,snapshot)}catch(e){if(valid()&&scope===snapshot)pendingMessage.value='原红票及真实原蓝票关系待核，请重新读取。'}
 finally{saving.value=false}
}
async function refreshRegistered(){
 if(registered.value?.id)resumeId.value=registered.value.id
 await resume()
}
async function save(){
 const snapshot=scope
 if(!canRegister.value)return
 const payload=buildPayload()
 if(!payload)return
 try{await ElMessageBox.confirm(['原蓝票 '+originalInvoice.value.invoice_no+' #'+payload.related_original_invoice_id,'实际红票号码 '+payload.invoice_no,'实际开票日 '+payload.issue_date,'变更类型 '+payload.change_type,'实际变更日 '+(payload.change_date||'未提供'),'价税合计 '+payload.amount_with_tax,'此步仅登记真实红票证据，不自动冲红或退款。'].join('\n'),'确认登记红票原件',{confirmButtonText:'登记原件',cancelButtonText:'取消',type:'warning'})}catch{return}
 if(!valid()||scope!==snapshot||!canRegister.value||JSON.stringify(payload)!==JSON.stringify(buildPayload()))return
 saving.value=true
 try{
  // Exact existing invoice number is searched over the complete actual ledger list,
  // never guessed by amount or by the first page, before a new evidence row is requested.
  const existing=await readAllPages(params=>invoicesApi.getInvoices(params,snapshot.api),{},()=>valid()&&scope===snapshot)
  if(!valid()||scope!==snapshot)return
  const matches=existing.filter(row=>String(row.invoice_no)===String(payload.invoice_no))
  if(matches.length){
   if(matches.length!==1||matches[0].is_red_invoice!==true||matches[0].related_original_invoice_id!==payload.related_original_invoice_id)throw Error('该票号已有记录，原红票关系待核，不另登记')
   if(await readRegistered(matches[0].id,snapshot,payload))ElMessage.info('该原红票已有真实登记记录；已读回，未新建。')
   return
  }
  registrationUnknown.value=true
  const response=await invoicesApi.quickCreateInvoice(payload,snapshot.api)
  if(!valid()||scope!==snapshot)return
  if(response?.entity_type!=='invoice'||!Number.isInteger(response.entity_id))throw Error('原红票登记回执尚未核实')
  if(await readRegistered(response.entity_id,snapshot,payload)){
   emit('saved',registered.value);ElMessage.info('已读取实际红票记录；以其实际入账日期为准。')
  }
 }catch(e){if(valid()&&scope===snapshot){pendingMessage.value='登记结果未核实，若上次请求可能成功，请先查列表中原票编号并读取原红票，不另登记。';emit('saved')}}
 finally{saving.value=false}
}
async function reviewRegistered(){
 if(!canReview.value)return
 const snapshot=scope,red=registered.value,blue=originalInvoice.value,basis=reviewBasis.value.trim()
 try{await ElMessageBox.confirm(['实际原蓝票 '+blue.invoice_no+' #'+blue.id,'实际红票 '+red.invoice_no+' #'+red.id,'已核对的真实税务依据 '+basis,'只记录本次人工复核；其他待核原因仍不解除，不入账、不退款。'].join('\n'),'确认认证进项红票税务复核',{confirmButtonText:'确认复核依据',cancelButtonText:'取消',type:'warning'})}catch{return}
 if(!valid()||scope!==snapshot||!canReview.value||registered.value!==red||originalInvoice.value!==blue||reviewBasis.value.trim()!==basis)return
 saving.value=true
 try{
  await invoicesApi.updateInvoice(red.id,{review_status:'confirmed',review_reason:basis},snapshot.api)
  if(!valid()||scope!==snapshot)return
  if(await readRegistered(red.id,snapshot,red)){
   if(registered.value.review_status==='confirmed'&&registered.value.review_reason===basis){
    emit('saved',registered.value);ElMessage.success('已读回本次实际复核依据；尚未冲红入账。')
   }else pendingMessage.value='实际复核尚未通过；请核对待核原因，不自动提交或冲红。'
  }
 }catch(e){if(valid()&&scope===snapshot){
  try{await readRegistered(red.id,snapshot,red)}catch{/* 保留待核，不猜结果 */}
  if(valid()&&scope===snapshot){
   if(registered.value?.id===red.id&&registered.value.review_status==='confirmed'&&registered.value.review_reason===basis){
    emit('saved',registered.value);ElMessage.info('已读回原次人工复核，未重复确认或冲红。')
   }else pendingMessage.value='复核结果仍待核或被拒绝，请核对服务提示及真实原票，不自动重试。'
  }
 }}
 finally{saving.value=false}
}
async function reverseRegistered(){
 if(!canReverse.value)return
 const snapshot=scope,red=registered.value,blue=originalInvoice.value,reason=reverseReason.value.trim()
 try{await ElMessageBox.confirm(['原蓝票 '+blue.invoice_no+' #'+blue.id,'已登记实际红票 '+red.invoice_no+' #'+red.id,'红票日期 '+red.issue_date,'实际变更日 '+(red.change_date||'待核'),'真实冲红依据 '+reason,'本次仅按这两张原件冲红，不自动退款；已有收付款以服务实际门禁为准。'].join('\n'),'确认冲红这一张原件',{confirmButtonText:'确认此红票',cancelButtonText:'取消',type:'warning'})}catch{return}
 if(!valid()||scope!==snapshot||!canReverse.value||registered.value!==red||originalInvoice.value!==blue||reverseReason.value.trim()!==reason)return
 saving.value=true
 try{
  await invoicesApi.reverseInvoice(blue.id,red.id,reason,snapshot.api)
  if(!valid()||scope!==snapshot)return
  if(await readRegistered(red.id,snapshot,red)){
   emit('saved',registered.value)
   if(registered.value?.booked_date)ElMessage.success('已读回该实际红票入账日期及原蓝票状态')
   else pendingMessage.value='冲红回执已返回，实际红票仍未核实入账；不自动再冲。'
  }
 }catch(e){if(valid()&&scope===snapshot){try{await readRegistered(red.id,snapshot,red)}catch{/*只读待核*/}if(valid()&&scope===snapshot){pendingMessage.value=registered.value?.booked_date?'已读回原红票实际入账事实，不重复冲红。':'冲红结果待核或服务拒绝，请先核对原票及真实收付款。';emit('saved')}}}
 finally{saving.value=false}
}
function close() {
  emit('update:modelValue', false)
}
</script>

<style scoped>
.red-summary {
  margin-bottom: 12px;
}
.red-lines {
  margin-top: 8px;
}
.red-warning {
  margin-top: 12px;
}
</style>
