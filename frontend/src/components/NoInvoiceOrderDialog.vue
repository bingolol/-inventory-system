<template>
  <el-dialog
    :model-value="visible"
    :title="dialogTitle"
    width="760px"
    destroy-on-close
    @update:model-value="$emit('update:visible', $event)"
  >
    <el-alert v-if="checking" title="正在查询原次登记…" type="info" :closable="false" show-icon />
    <el-alert v-else-if="lookupError" :title="lookupError" type="error" :closable="false" show-icon />
    <el-alert v-else-if="pendingAttempt?.state === 'reserved' && pendingAttempt.review && ['current','session_changed','lifecycle_changed'].includes(pendingAttempt.scope_state)" type="warning" :closable="false" show-icon data-testid="no-invoice-recovery">
      <template #title>{{ pendingAttempt.scope_state==='lifecycle_changed'?'账套停启前的原次不能继续执行':'这笔无票单还没有明确结果，请先核对原次' }}</template>
      <p>原业务日期：{{ pendingAttempt.review.business_date }}。<span v-if="pendingAttempt.scope_state==='lifecycle_changed'">系统已核对未入账，明确放弃后才可另记新单。</span><span v-else>账本可能已经生成原单及凭证；不要另录同一笔。</span></p>
      <details>
        <summary>查看原次单据</summary>
        <p>{{ partnerLabel }}：{{ pendingPartnerName }}</p>
        <p>{{ pendingPaymentLine }}</p>
        <p v-for="line in pendingAdvanceLines" :key="line">{{ line }}</p>
        <p v-if="orderType === 'purchase'">采购用途：{{ optionLabel(enumsStore.purchasePurposeOptions, pendingAttempt.review.purpose) }}；支付方式：{{ optionLabel(enumsStore.paymentMethodOptions, pendingAttempt.review.payment_method) }}</p>
        <p v-if="orderType === 'sale'">税率：{{ pendingAttempt.review.tax_rate == null ? '由系统按账套身份确定' : optionLabel(TAX_RATE_OPTIONS, Number(pendingAttempt.review.tax_rate)) }}</p>
        <p v-if="pendingAttempt.review.has_notes || pendingAttempt.review.has_evidence">原次还包含{{ pendingAttempt.review.has_notes ? '备注' : '' }}{{ pendingAttempt.review.has_evidence && pendingAttempt.review.has_notes ? '、' : '' }}{{ pendingAttempt.review.has_evidence ? '凭据说明' : '' }}<span v-if="pendingAttempt.scope_state!=='lifecycle_changed'">，将按原内容登记</span>。</p>
        <ul>
          <li v-for="(row, index) in pendingAttempt.review.items" :key="index">
            {{ pendingProductName(row.product_id) }}，数量 {{ row.quantity }}，原单价 {{ row.gross_unit_price ?? row.unit_price }}
          </li>
        </ul>
      </details>
      <p v-if="pendingAttempt.scope_state==='lifecycle_changed'">只允许重新核对后明确放弃未登记原次并留痕，不会恢复旧批准、执行旧单或删除已登记的真实原单。</p>
      <p v-else>核对沿用原来填写的单据与凭据。若已登记，返回原单；若没有成功提交，会按原内容登记一次。</p>
    </el-alert>

    <el-alert v-if="pendingAttempt && !resultSummary && (!['current','session_changed','lifecycle_changed'].includes(pendingAttempt.scope_state)||pendingAttempt.state==='needs_review'||!pendingAttempt.review)" title="原次状态待核，不能另记或自动重试；请重新读取原次" type="warning" :closable="false"/>
    <el-alert v-if="!resultSummary && !pendingAttempt && !checking && !lookupError" type="info" :closable="false" show-icon style="margin-bottom:12px">
      <template #title>
        <span v-if="orderType === 'sale'">无票销售不开发票：单价填<b>含税成交单价</b>（顾客实付），不含税收入与销项税由系统按身份征收率分离。先保存销售单；已实际收款的，请关联该销售单另行登记收款，并明确选择收款账户。</span>
        <span v-else>无票采购不取得发票：单价填<b>实际成交单价</b>（直接进存货成本），不产生进项税。</span>
      </template>
    </el-alert>

    <el-form v-if="!resultSummary && !pendingAttempt && !checking && !lookupError" label-width="100px">
      <el-form-item :label="partnerLabel" :required="orderType === 'purchase'">
        <el-select v-model="form.partner_id" filterable clearable style="width:100%" :placeholder="partnerPlaceholder">
          <el-option v-for="p in partners" :key="p.id" :label="p.name" :value="p.id" />
        </el-select>
      </el-form-item>

      <el-form-item :label="dateLabel" required>
        <el-date-picker v-model="form.business_date" type="date" format="YYYY-MM-DD" value-format="YYYY-MM-DD" style="width:100%" />
      </el-form-item>

      <el-form-item v-if="orderType === 'purchase'" label="采购用途" required>
        <el-select v-model="form.purpose" style="width:100%">
          <el-option v-for="opt in enumsStore.purchasePurposeOptions" :key="opt.value" :label="opt.label" :value="opt.value" />
        </el-select>
      </el-form-item>

      <el-form-item v-if="orderType === 'purchase'" label="支付方式" required>
        <el-select v-model="form.payment_method" style="width:100%" @change="choosePurchaseMethod">
          <el-option v-for="opt in enumsStore.paymentMethodOptions" :key="opt.value" :label="opt.label" :value="opt.value" />
        </el-select>
      </el-form-item>

      <template v-if="orderType==='purchase'&&form.payment_method==='private_advance'">
        <el-alert type="info" :closable="false" title="仅实际已经由个人全额付清供应商的采购。供应商已经收款，账本仍欠实际垫付人；不等于公司已经偿还。"/>
        <el-form-item label="实际垫付人" required><el-input v-model="form.advancer_name" maxlength="100" placeholder="实际付款人姓名，不默认本人或老板"/></el-form-item>
        <el-form-item label="实际垫付日期" required><el-date-picker v-model="form.advance_date" value-format="YYYY-MM-DD" type="date" placeholder="实际对供应商付款日"/></el-form-item>
      </template>
      <el-form-item :label="paymentStatusLabel" required>
        <el-select v-model="form.payment_status" style="width:100%">
          <el-option v-for="opt in paymentStatusOptions" :key="opt.value" :label="opt.label" :value="opt.value" />
        </el-select>
      </el-form-item>

      <!-- 小规模账本不显示税率（后端按政策征收率分离）；取不到身份时显示下拉但默认空，不猜值 -->
      <el-form-item v-if="showTaxRate" label="适用税率" :required="taxRateRequired">
        <el-select v-model="form.tax_rate" clearable :placeholder="taxRateRequired ? '一般纳税人必填' : '请选择'" style="width:100%">
          <el-option v-for="opt in TAX_RATE_OPTIONS" :key="opt.value" :label="opt.label" :value="opt.value" />
        </el-select>
      </el-form-item>

      <el-form-item label="凭据说明">
        <el-input v-model="form.evidence" type="textarea" :rows="2" maxlength="4000" show-word-limit
          :placeholder="orderType === 'sale' ? '如：微信收款截图、送货单、口述原文（空=未登记，系统不伪造）' : '如：手写收据、转账记录、口述原文（空=未登记，系统不伪造）'" />
      </el-form-item>

      <el-form-item label="备注">
        <el-input v-model="form.notes" type="textarea" :rows="2" />
      </el-form-item>

      <p class="idempotency-hint">提交时由系统保留原次。刷新或重新打开后可核对原单，不会自动另记一笔。</p>
    </el-form>

    <div v-if="!resultSummary && !pendingAttempt && !checking && !lookupError" class="items-block">
      <div class="items-title">明细（{{ priceColumnLabel }}）</div>
      <el-table :data="form.items" size="small" border style="width:100%">
        <el-table-column label="商品" min-width="180">
          <template #default="{ row }">
            <el-select v-model="row.product_id" filterable placeholder="选择商品" size="small" style="width:100%">
              <el-option v-for="p in products" :key="p.id" :label="productLabel(p)" :value="p.id" />
            </el-select>
          </template>
        </el-table-column>
        <el-table-column label="数量" width="110">
          <template #default="{ row }">
            <NumberInput v-model="row.quantity" :min="1" :precision="0" size="small" style="width:100px" />
          </template>
        </el-table-column>
        <el-table-column :label="priceColumnLabel" width="150">
          <template #default="{ row }">
            <NumberInput v-model="row.price" :min="0" :precision="2" size="small" style="width:130px" />
          </template>
        </el-table-column>
        <el-table-column label="小计" width="110" align="right">
          <template #default="{ row }"><span class="money">¥{{ formatMoney(lineSubtotal(row)) }}</span></template>
        </el-table-column>
        <el-table-column label="操作" width="70">
          <template #default="{ $index }">
            <el-button size="small" link type="danger" @click="removeItem($index)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>
      <div class="items-footer">
        <el-button size="small" @click="addItem">添加商品</el-button>
        <span class="items-total">{{ subtotalLabel }}：¥{{ formatMoney(itemsTotal) }}</span>
      </div>
    </div>

    <el-alert v-if="resultSummary"
      :type="resultSummary.originalFactsAvailable && resultSummary.current?.posting_status === 'posted' ? 'success' : 'warning'"
      :closable="false" style="margin-top:12px" data-testid="no-invoice-result-status">
      <template #title>
        <span v-if="!resultSummary.originalFactsAvailable">原次 {{ resultSummary.orderNo }} 存在，首次成功回执待人工核对，不能另录。</span>
        <span v-else-if="resultSummary.idempotentReplay">沿用原单 {{ resultSummary.orderNo }}，本次未新增记录。</span>
        <span v-else>本次原单 {{ resultSummary.orderNo }} 已登记。</span>
      </template>
      <div class="result-lines">
        <p v-if="resultSummary.current" data-testid="no-invoice-current-state">
          当前单据：<b>{{ resultSummary.current.order_status_label || '订单状态待核对' }}</b>；
          <b>{{ resultSummary.current.posting_status_label || '当前凭证链待核对' }}</b>
        </p>
        <p v-else>当前单据及凭证状态尚未核实。</p>
        <div v-if="resultSummary.originalFactsAvailable && resultSummary.orderType === 'sale'">
          首次含税合计：<b>¥{{ formatMoney(resultSummary.totalPrice) }}</b>
          ；其中销项税：<b>¥{{ formatMoney(resultSummary.taxAmount) }}</b>
          ；不含税收入：<b>¥{{ formatMoney(resultSummary.netAmount) }}</b>
        </div>
        <div v-else-if="resultSummary.originalFactsAvailable">
          首次合计（进存货成本）：<b>¥{{ formatMoney(resultSummary.totalPrice) }}</b>
          <span v-if="resultSummary.inventoryAccountCode">；存货科目：<b>{{ resultSummary.inventoryAccountCode }}</b></span>
        </div>
        <p v-if="resultSummary.personalAdvanceOriginal">首次实际垫付原始明细 #{{resultSummary.personalAdvanceOriginal.advance_id}}：{{resultSummary.personalAdvanceOriginal.advancer_name}}，实际日期 {{resultSummary.personalAdvanceOriginal.advance_date}}，实付供应商 ¥{{formatMoney(resultSummary.personalAdvanceOriginal.amount)}}。</p>
        <p v-if="resultSummary.personalAdvanceOriginal">当前{{resultSummary.personalAdvanceCurrent?resultSummary.personalAdvanceCurrent.is_reversed?'已冲红':'垫付偿还状态：'+(enumsStore.getLabel('payment_status',resultSummary.personalAdvanceCurrent.repayment_status)||'待核'):'实际垫付状态待核'}}；历史原次与当前明细分别核对。</p>
        <p v-if="resultSummary.current?.posting_status === 'reversed'">原凭证已冲红，历史成功回执不代表本单现在仍然入账。</p>
        <p v-if="!resultSummary.canAcknowledge">先核对原单和凭证，当前不能另录。</p>
      </div>
    </el-alert>

    <template #footer>
      <div v-if="desktopVisuals && !resultSummary && !pendingAttempt && !checking && !lookupError" class="order-review" data-testid="no-invoice-review">
        <span><strong>提交前核对</strong> · {{ subtotalLabel }} <strong>¥{{ formatMoney(itemsTotal) }}</strong></span>
        <span class="page-action-hint">核对业务日期、单据金额和{{ paymentStatusLabel }}；提交成功即入账，不是草稿。</span>
      </div>
      <el-button @click="$emit('update:visible', false)">关闭</el-button>
      <el-button v-if="lookupError" :disabled="!scope" :loading="checking" @click="retryLookup">重新查询原次</el-button>
      <template v-else-if="resultSummary">
        <el-button v-if="resultSummary.canAcknowledge" :disabled="!scope?.writable" type="primary" :loading="submitting" @click="release('acknowledge_recorded')">已核对原单，另记一笔</el-button>
        <el-button v-else :loading="checking" @click="retryLookup">重新查询原次</el-button>
      </template>
      <template v-else-if="pendingAttempt">
        <el-popconfirm title="只放弃确认未入账的原次。若已入账，系统会保留原单与回执。" @confirm="release('discard_not_recorded')">
          <template #reference><el-button :disabled="submitting||!scope?.writable||!canResolveAttempt(pendingAttempt,'discard_not_recorded')">放弃未入账原次</el-button></template>
        </el-popconfirm>
        <el-button v-if="pendingAttempt.scope_state!=='lifecycle_changed'" type="primary" :disabled="!scope?.writable||!['current','session_changed'].includes(pendingAttempt?.scope_state)||!pendingAttempt?.review" :loading="submitting" @click="retryOriginal">核对原次或重试原单</el-button>
      </template>
      <el-button v-else-if="!checking && !pendingAttempt" type="primary" :disabled="!scope?.writable" :loading="submitting" @click="submit">提交</el-button>
      <el-button v-if="pendingAttempt && (!['current','session_changed'].includes(pendingAttempt.scope_state)||pendingAttempt.state==='needs_review')" :loading="checking" @click="retryLookup">重新读取原次</el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import { computed, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { useEnumsStore } from '../stores/enums'
import { useAccountStore } from '../stores/account'
import { useAuthStore } from '../stores/auth'
import {createLedgerScope} from '../utils/ledgerScope'
import {attemptReviewParameters,canResolveAttempt} from '../utils/attemptReview'
import { TAX_RATE_OPTIONS } from '../constants/taxRates'
import { formatMoney } from '../utils/format'
import NumberInput from './NumberInput.vue'
import { today } from '../utils/date'
import { useDesktopVisuals } from '../composables/useDesktopVisuals'
import { legacyNoInvoiceAttemptPresent } from '../utils/noInvoiceAttempt'
import { handleError } from '../utils/errorHandler'
import ordersApi from '../api/orders'
import {
  createIdempotencyKey,
  buildNoInvoiceSalePayload,
  buildNoInvoicePurchasePayload,
  summarizeNoInvoiceResult,
} from '../utils/noInvoiceOrder'

const props = defineProps({
  visible: { type: Boolean, default: false },
  orderType: { type: String, required: true },
  products: { type: Array, default: () => [] },
  partners: { type: Array, default: () => [] },
})

const emit = defineEmits(['update:visible', 'saved'])

const desktopVisuals = useDesktopVisuals()
const enumsStore = useEnumsStore()
const accountStore = useAccountStore()
const authStore = useAuthStore()
const authority=createLedgerScope()
const scope=computed(()=>{
  const captured=authority.capture()
  if(!captured.verified||!authStore.username)return null
  return {key:JSON.stringify([captured.key,props.orderType]),orderType:props.orderType,
    instanceId:accountStore.instanceId,accountId:accountStore.currentAccountId,username:authStore.username,writable:captured.writable,
    api:{...captured.api,_boundNoInvoiceUsername:authStore.username}}
})


const isSale = computed(() => props.orderType === 'sale')
const dialogTitle = computed(() => (isSale.value ? '新建无票销售' : '新建无票采购'))
const partnerLabel = computed(() => (isSale.value ? '客户（可空=散客）' : '供应商'))
const partnerPlaceholder = computed(() => (isSale.value ? '选择客户，留空按散客处理' : '选择供应商'))
const dateLabel = computed(() => (isSale.value ? '销售日期' : '采购日期'))
const paymentStatusOptions = computed(() => isSale.value
  ? enumsStore.noInvoiceSaleInitialPaymentStatusOptions
  : enumsStore.paymentStatusOptions.filter(option=>option.value===(form.payment_method==='private_advance'?'paid':'unpaid')))
const paymentStatusLabel = computed(() => (isSale.value?'收款状态':form.payment_method==='private_advance'?'供应商实际收款状态':'付款状态'))
const priceColumnLabel = computed(() => (isSale.value ? '含税成交单价' : '实际成交单价'))
const subtotalLabel = computed(() => (isSale.value ? '含税合计' : '合计'))

// 账本身份决定是否显示税率：小规模由后端按政策征收率分离，不显示；
// 一般纳税人必填；身份取不到时显示下拉但默认空（不猜默认值）。
const taxpayerType = computed(() => accountStore.currentAccount?.taxpayer_type || '')
const showTaxRate = computed(() => isSale.value && taxpayerType.value !== 'small_scale' && taxpayerType.value !== 'small_micro')
const taxRateRequired = computed(() => isSale.value && taxpayerType.value === 'general')

const emptyItem = () => ({ product_id: null, quantity: 1, price: null })

const form = reactive({
  partner_id: null,
  business_date: today(),
  purpose: 'resale',
  payment_method: 'company',
  payment_status: 'unpaid',
  advancer_name:'',advance_date:'',
  tax_rate: null,
  evidence: '',
  notes: '',
  items: [emptyItem()],
})

const idempotencyKey = ref(createIdempotencyKey())
const submitting = ref(false)
const resultSummary = ref(null)
const pendingAttempt = ref(null)
const lookupError = ref('')
const checking = ref(false)
let viewRequest = 0
const pendingPartnerName = computed(() => {
  const id = pendingAttempt.value?.review?.partner_id
  if (id == null) return '散客'
  return props.partners.find(partner => partner.id === id)?.name ?? `编号 ${id}`
})
const pendingProductName = id => props.products.find(product => product.id === id)?.name ?? `商品编号 ${id}`
const optionLabel = (options, value) => options.find(option => String(option.value) === String(value))?.label ?? '待核对'
// The review reflects the server-held original, not the reset input form.
const pendingPrivateAdvance = computed(() => props.orderType === 'purchase' &&
  pendingAttempt.value?.review?.payment_method === 'private_advance')
const pendingPaymentLine = computed(() => {
  const status = pendingAttempt.value?.review?.payment_status
  const label = isSale.value ? '收款状态' : pendingPrivateAdvance.value ? '供应商实际收款状态' : '付款状态'
  const value = pendingPrivateAdvance.value && status === 'paid'
    ? '已全额付清供应商'
    : optionLabel(enumsStore.paymentStatusOptions, status)
  return label + '：' + value
})
const pendingAdvanceLines = computed(() => {
  if (!pendingPrivateAdvance.value) return []
  const review = pendingAttempt.value.review
  return [
    '实际垫付人：' + (review.advancer_name || '未核实'),
    '实际垫付日期：' + (review.advance_date || '未核实'),
  ]
})
const retryLookupText = '无法查询原次登记；在确认前不要重新录入同一笔。'

function resetForm() {
  form.partner_id = null
  form.business_date = today()
  form.purpose = 'resale'
  form.payment_method = 'company'
  form.payment_status='unpaid'
  form.advancer_name='';form.advance_date=''
  form.tax_rate = null
  form.evidence = ''
  form.notes = ''
  form.items = [emptyItem()]
  resultSummary.value = null
}

watch([() => props.visible, () => scope.value?.key], ([open]) => {
  viewRequest += 1
  pendingAttempt.value = null
  lookupError.value = ''
  checking.value = false
  if (!open) return
  resetForm()
  if (scope.value) loadAttempt(scope.value)
  else lookupError.value = '尚未核实登录人或账套身份。请重新选择当前账套。'
}, { immediate: true })

function choosePurchaseMethod(){form.advancer_name='';form.advance_date='';form.payment_status=''}
function sameScope(binding) {
  return props.visible && scope.value?.key === binding.key
}

function showAttempt(attempt, binding, replay = true) {
  if (!sameScope(binding)) return
  pendingAttempt.value = attempt
  resultSummary.value = attempt?.state === 'committed'&&['current','session_changed','lifecycle_changed'].includes(attempt.scope_state)&&attempt.receipt
    ? summarizeNoInvoiceResult({
      orderType: binding.orderType,
      response: { data: { ...attempt.receipt, idempotent_replay: replay } },
    }) : null
}

async function loadAttempt(binding) {
  const request = ++viewRequest
  checking.value = true
  lookupError.value = ''
  try {
    const response = await ordersApi.fetchNoInvoiceAttempt(binding.orderType, binding.api)
    if (request !== viewRequest || !sameScope(binding)) return
    if(!response||!('attempt' in response))throw new Error('原次状态缺失')
    showAttempt(response.attempt, binding)
    // 旧审核版的标签暂存没有不可复用账套代际，只作人工回查信号；
    // 不显示、复制、迁移业务正文，也不把旧内容当一笔新单发送。
    if (!response.attempt && legacyNoInvoiceAttemptPresent(binding)) {
      lookupError.value = '本标签还有旧版未核实的原次。请在原账套核对凭证与原单，勿重录。'
    }
  } catch {
    if (request === viewRequest && sameScope(binding)) lookupError.value = retryLookupText
  } finally {
    if (request === viewRequest && sameScope(binding)) checking.value = false
  }
}

function retryLookup() {
  if (scope.value && !checking.value && !submitting.value) return loadAttempt(scope.value)
}

const productLabel = (p) => (p.sku ? `${p.name} (${p.sku})` : p.name)
const lineSubtotal = (row) => Number(row.quantity || 0) * Number(row.price || 0)
const itemsTotal = computed(() => form.items.reduce((sum, row) => sum + lineSubtotal(row), 0))

function addItem() { form.items.push(emptyItem()) }
function removeItem(index) { form.items.splice(index, 1) }

function validItems() {
  return form.items.filter(row => row.product_id && Number(row.quantity) > 0 && Number(row.price) > 0)
}

async function submit() {
  if (submitting.value || pendingAttempt.value || resultSummary.value || lookupError.value || checking.value) return
  const binding = scope.value
  const request = viewRequest
  if (!binding?.writable) {
    ElMessage.warning('账本或服务身份还没有核对，暂不能登记无票单')
    return
  }
  if (isSale.value) {
    if (!paymentStatusOptions.value.length) {
      ElMessage.warning('无票销售收款状态暂不可用，请刷新后重试')
      return
    }
    if (!paymentStatusOptions.value.some(option => option.value === form.payment_status)) {
      ElMessage.warning('请选有效的初始收款状态；实际收款请关联销售单另行登记，并选择收款账户')
      return
    }
    if (taxRateRequired.value && (form.tax_rate === null || form.tax_rate === undefined || form.tax_rate === '')) {
      ElMessage.warning('一般纳税人无票销售必须选择适用税率')
      return
    }
  } else if (!form.partner_id) {
    ElMessage.warning('请选择供应商')
    return
  }
  if(!isSale.value){
    if(!paymentStatusOptions.value.some(item=>item.value===form.payment_status)){ElMessage.warning('请明确选择真实供应商付款状态；无票公司采购先登记未付原单');return}
    if(form.payment_method==='private_advance'&&(!form.advancer_name.trim()||!/^\d{4}-\d{2}-\d{2}$/.test(form.advance_date)||form.advance_date<form.business_date||form.advance_date>today()||form.payment_status!=='paid')){ElMessage.warning('请明确实际垫付人、实际全额付清及合法垫付日期；不能默认');return}
  }
  const rows = validItems()
  if (rows.length === 0) {
    ElMessage.warning(`请至少填写一行有效商品（商品、数量、${priceColumnLabel.value}）`)
    return
  }
  if (!form.business_date) {
    ElMessage.warning('请选择业务日期')
    return
  }

  const items = rows.map(row => ({
    product_id: row.product_id,
    quantity: Number(row.quantity),
    ...(isSale.value ? { gross_unit_price: Number(row.price) } : { unit_price: Number(row.price) }),
  }))
  const payload = isSale.value
    ? buildNoInvoiceSalePayload({ form, items, idempotencyKey: idempotencyKey.value })
    : buildNoInvoicePurchasePayload({ form, items, idempotencyKey: idempotencyKey.value })
  submitting.value = true
  try {
    const result = await ordersApi.reserveNoInvoiceAttempt(binding.orderType, payload, binding.api)
    if (request !== viewRequest || !sameScope(binding)) return
    showAttempt(result.attempt, binding)
    // 另一个标签已先保留时，当前提交不能替它自动执行。
    if (result.created && result.attempt?.state === 'reserved' && !result.attempt.requires_reauthorization && result.attempt.scope_state==='current') await sendOriginal(binding, result.attempt.attempt_id, request)
  } catch (error) {
    if (request === viewRequest && sameScope(binding)) {
      handleError(error, { defaultMsg: retryLookupText })
      await loadAttempt(binding)
    }
  } finally {
    submitting.value = false
  }
}

async function retryOriginal() {
  const binding = scope.value
  const request = viewRequest
  if (!binding?.writable || submitting.value || checking.value || lookupError.value || pendingAttempt.value?.state !== 'reserved') return
  const attempt=pendingAttempt.value, review=attempt.review
  if(!review||attempt.scope_state==='lifecycle_changed')return
  if(binding.orderType==='purchase'&&review.payment_method==='private_advance'&&(!review.advancer_name||!review.advance_date||review.payment_status!=='paid')){lookupError.value='旧原次实际垫付事实未核实，只能查原单，不能另记或替补人/日期。';return}
  const params=await attemptReviewParameters(attempt,()=>request===viewRequest&&sameScope(binding)&&pendingAttempt.value===attempt,
    ['原业务日期：'+review.business_date,partnerLabel.value+'：'+pendingPartnerName.value,
      pendingPaymentLine.value,...pendingAdvanceLines.value,
      ...review.items.map(row=>pendingProductName(row.product_id)+' × '+row.quantity+'，原单价 '+(row.gross_unit_price??row.unit_price))])
  if(params===null||!sameScope(binding)||pendingAttempt.value!==attempt||submitting.value)return
  submitting.value = true
  try {
    await sendOriginal(binding, attempt.attempt_id, request,params)
  } finally {
    submitting.value = false
  }
}

async function sendOriginal(binding, attemptId, request,review) {
  try {
    const result = await ordersApi.executeNoInvoiceAttempt(binding.orderType, attemptId, binding.api,review)
    if (request !== viewRequest || !sameScope(binding)) return
    showAttempt(result.attempt, binding, result.replay)
    if (resultSummary.value) {
      if (resultSummary.value.current?.posting_status === 'posted' && resultSummary.value.originalFactsAvailable) {
        ElMessage.success(result.replay ? '已返回原单，未重复登记' : '无票单已登记')
      } else {
        ElMessage.warning('已返回原单，请核对当前凭证状态，勿重复登记')
      }
      emit('saved', resultSummary.value)
    }
  } catch (error) {
    if (request !== viewRequest || !sameScope(binding)) return
    handleError(error, { defaultMsg: '没有收到明确的登记回执，请核对原次，不要重新录入。' })
    await loadAttempt(binding)
  }
}

async function release(disposition) {
  const binding = scope.value
  const request = viewRequest
  const attempt = pendingAttempt.value
  if (!binding?.writable || !attempt || !canResolveAttempt(attempt,disposition) || checking.value || submitting.value || lookupError.value) return
  if (disposition === 'acknowledge_recorded' && !resultSummary.value?.canAcknowledge) return
  const details=['原次编号 '+attempt.attempt_id]
  if(disposition==='acknowledge_recorded'){
    details.push('已登记原单 '+resultSummary.value.orderNo+'，首次合计 ¥'+formatMoney(resultSummary.value.totalPrice))
  }else if(attempt.review){
    details.push('原日期 '+attempt.review.business_date,partnerLabel.value+' '+pendingPartnerName.value,
      ...attempt.review.items.map(row=>pendingProductName(row.product_id)+' × '+row.quantity+'，原单价 '+(row.gross_unit_price??row.unit_price)))
  }
  const verb=disposition==='acknowledge_recorded'?'核对已登记原单':'仅放弃确认未登记的原次'
  const review=await attemptReviewParameters(attempt,()=>request===viewRequest&&sameScope(binding)&&pendingAttempt.value===attempt,details,verb,disposition)
  if(review===null||submitting.value||pendingAttempt.value!==attempt||!sameScope(binding))return
  submitting.value = true
  try {
    await ordersApi.resolveNoInvoiceAttempt(binding.orderType, attempt.attempt_id, disposition, binding.api,review)
    if (request !== viewRequest || !sameScope(binding)) return
    resetForm()
    idempotencyKey.value = createIdempotencyKey()
    await loadAttempt(binding)
  } catch (error) {
    if (request !== viewRequest || !sameScope(binding)) return
    handleError(error, { defaultMsg: '原次还不能安全结束，请先核对原单。' })
    await loadAttempt(binding)
  } finally {
    submitting.value = false
  }
}

defineExpose({ form, idempotencyKey, submit, addItem, removeItem, showTaxRate, taxRateRequired, retryOriginal })
</script>

<style scoped>
.idempotency-hint { color: var(--el-text-color-secondary); font-size: 12px; line-height: 1.6; }
.items-block { margin-top: 4px; }
.items-title { font-weight: 600; margin-bottom: 8px; }
.items-footer { margin-top: 8px; display: flex; justify-content: space-between; align-items: center; }
.items-total { font-weight: 600; color: var(--el-color-primary); }
.result-lines { margin-top: 6px; font-size: 13px; }
.order-review {
  display: grid;
  gap: var(--spacing-1);
  text-align: start;
  margin-bottom: var(--spacing-2);
}
.order-review > span:first-child { color: var(--text-primary); }
</style>
