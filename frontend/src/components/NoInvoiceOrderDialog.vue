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
    <el-alert v-else-if="pendingAttempt?.state === 'reserved'" type="warning" :closable="false" show-icon data-testid="no-invoice-recovery">
      <template #title>这笔无票单还没有明确结果，请先核对原次</template>
      <p>原业务日期：{{ pendingAttempt.review.business_date }}。账本可能已经生成原单及凭证；不要另录同一笔。</p>
      <details>
        <summary>查看原次单据</summary>
        <p>{{ partnerLabel }}：{{ pendingPartnerName }}</p>
        <p>{{ paymentStatusLabel }}：{{ optionLabel(paymentStatusOptions, pendingAttempt.review.payment_status) }}</p>
        <p v-if="orderType === 'purchase'">采购用途：{{ optionLabel(enumsStore.purchasePurposeOptions, pendingAttempt.review.purpose) }}；支付方式：{{ optionLabel(enumsStore.paymentMethodOptions, pendingAttempt.review.payment_method) }}</p>
        <p v-if="orderType === 'sale'">税率：{{ pendingAttempt.review.tax_rate == null ? '由系统按账套身份确定' : optionLabel(TAX_RATE_OPTIONS, Number(pendingAttempt.review.tax_rate)) }}</p>
        <p v-if="pendingAttempt.review.has_notes || pendingAttempt.review.has_evidence">原次还包含{{ pendingAttempt.review.has_notes ? '备注' : '' }}{{ pendingAttempt.review.has_evidence && pendingAttempt.review.has_notes ? '、' : '' }}{{ pendingAttempt.review.has_evidence ? '凭据说明' : '' }}，将按原内容登记。</p>
        <ul>
          <li v-for="(row, index) in pendingAttempt.review.items" :key="index">
            {{ pendingProductName(row.product_id) }}，数量 {{ row.quantity }}，原单价 {{ row.gross_unit_price ?? row.unit_price }}
          </li>
        </ul>
      </details>
      <p>核对沿用原来填写的单据与凭据。若已登记，返回原单；若没有成功提交，会按原内容登记一次。</p>
    </el-alert>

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
        <el-select v-model="form.payment_method" style="width:100%">
          <el-option v-for="opt in enumsStore.paymentMethodOptions" :key="opt.value" :label="opt.label" :value="opt.value" />
        </el-select>
      </el-form-item>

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

    <el-alert v-if="resultSummary" type="success" :closable="false" style="margin-top:12px">
      <template #title>
        <span v-if="resultSummary.idempotentReplay">该单已存在（幂等键命中），沿用原单 {{ resultSummary.orderNo }}，未新增记录</span>
        <span v-else>已入账：单号 {{ resultSummary.orderNo }}</span>
      </template>
      <div class="result-lines">
        <div v-if="resultSummary.orderType === 'sale'">
          含税合计：<b>¥{{ formatMoney(resultSummary.totalPrice) }}</b>
          ；其中销项税：<b>¥{{ formatMoney(resultSummary.taxAmount) }}</b>
          ；不含税收入：<b>¥{{ formatMoney(resultSummary.netAmount) }}</b>
        </div>
        <div v-else>
          合计（进存货成本）：<b>¥{{ formatMoney(resultSummary.totalPrice) }}</b>
          <span v-if="resultSummary.inventoryAccountCode">；存货科目：<b>{{ resultSummary.inventoryAccountCode }}</b></span>
        </div>
      </div>
    </el-alert>

    <template #footer>
      <div v-if="desktopVisuals && !resultSummary && !pendingAttempt && !checking && !lookupError" class="order-review" data-testid="no-invoice-review">
        <span><strong>提交前核对</strong> · {{ subtotalLabel }} <strong>¥{{ formatMoney(itemsTotal) }}</strong></span>
        <span class="page-action-hint">核对业务日期、单据金额和{{ paymentStatusLabel }}；提交成功即入账，不是草稿。</span>
      </div>
      <el-button @click="$emit('update:visible', false)">关闭</el-button>
      <el-button v-if="lookupError" :disabled="!scope" :loading="checking" @click="retryLookup">重新查询原次</el-button>
      <el-button v-else-if="resultSummary" type="primary" :loading="submitting" @click="release('acknowledge_recorded')">已核对原单，另记一笔</el-button>
      <template v-else-if="pendingAttempt">
        <el-popconfirm title="只放弃确认未入账的原次。若已入账，系统会保留原单与回执。" @confirm="release('discard_not_recorded')">
          <template #reference><el-button :disabled="submitting">放弃未入账原次</el-button></template>
        </el-popconfirm>
        <el-button type="primary" :loading="submitting" @click="retryOriginal">核对原次或重试原单</el-button>
      </template>
      <el-button v-else-if="!checking" type="primary" :loading="submitting" @click="submit">提交</el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import { computed, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { useEnumsStore } from '../stores/enums'
import { useAccountStore } from '../stores/account'
import { useAuthStore } from '../stores/auth'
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
const scope = computed(() => {
  const instanceId = accountStore.instanceId
  const accountId = accountStore.currentAccountId
  const ledgerUid = accountStore.currentAccount?.ledger_uid
  const username = authStore.username
  if (!instanceId || !accountId || !ledgerUid || !username) return null
  return { key: JSON.stringify([instanceId, accountId, ledgerUid, username, props.orderType]),
    orderType: props.orderType, instanceId, accountId, username, api: {
      _boundInstanceId: instanceId,
      _boundAccountId: accountId,
      _boundLedgerUid: ledgerUid,
      _boundNoInvoiceUsername: username,
      headers: { 'X-Ledger-UID': ledgerUid },
    } }
})

const isSale = computed(() => props.orderType === 'sale')
const dialogTitle = computed(() => (isSale.value ? '新建无票销售' : '新建无票采购'))
const partnerLabel = computed(() => (isSale.value ? '客户（可空=散客）' : '供应商'))
const partnerPlaceholder = computed(() => (isSale.value ? '选择客户，留空按散客处理' : '选择供应商'))
const dateLabel = computed(() => (isSale.value ? '销售日期' : '采购日期'))
const paymentStatusOptions = computed(() => isSale.value
  ? enumsStore.noInvoiceSaleInitialPaymentStatusOptions
  : enumsStore.paymentStatusOptions)
const paymentStatusLabel = computed(() => (isSale.value ? '收款状态' : '付款状态'))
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
const retryLookupText = '无法查询原次登记；在确认前不要重新录入同一笔。'

function resetForm() {
  form.partner_id = null
  form.business_date = today()
  form.purpose = 'resale'
  form.payment_method = 'company'
  form.payment_status = 'unpaid'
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

function sameScope(binding) {
  return props.visible && scope.value?.key === binding.key
}

function showAttempt(attempt, binding, replay = true) {
  if (!sameScope(binding)) return
  pendingAttempt.value = attempt
  resultSummary.value = attempt?.state === 'committed'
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
  if (!binding) {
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
    if (result.created && result.attempt?.state === 'reserved') await sendOriginal(binding, result.attempt.attempt_id, request)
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
  if (!binding || submitting.value || checking.value || lookupError.value || pendingAttempt.value?.state !== 'reserved') return
  submitting.value = true
  try {
    await sendOriginal(binding, pendingAttempt.value.attempt_id, request)
  } finally {
    submitting.value = false
  }
}

async function sendOriginal(binding, attemptId, request) {
  try {
    const result = await ordersApi.executeNoInvoiceAttempt(binding.orderType, attemptId, binding.api)
    if (request !== viewRequest || !sameScope(binding)) return
    showAttempt(result.attempt, binding, result.replay)
    if (resultSummary.value) {
      ElMessage.success(result.replay ? '已返回原单，未重复登记' : '无票单已登记')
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
  if (!binding || !attempt || checking.value || submitting.value || lookupError.value) return
  submitting.value = true
  try {
    await ordersApi.resolveNoInvoiceAttempt(binding.orderType, attempt.attempt_id, disposition, binding.api)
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
