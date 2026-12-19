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
    <el-form label-width="110px">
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
        ¥{{ formatMoney(originalInvoice.red_applied_with_tax) }}，未红冲
        ¥{{ formatMoney(originalInvoice.remaining_with_tax) }}
        <span v-if="originalInvoice.red_pending_count">
          ；另有 {{ originalInvoice.red_pending_count }} 张草稿红票不计入已红冲
        </span>
      </div>
    </el-alert>

    <el-table
      v-if="originalInvoice"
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
          {{ row.applied_quantity }} 件 / ¥{{ formatMoney(row.applied_with_tax) }}
        </template>
      </el-table-column>
      <el-table-column label="剩余可冲" width="150" align="right">
        <template #default="{ row }">
          {{ row.remaining_quantity }} 件 / ¥{{ formatMoney(row.remaining_with_tax) }}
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

    <el-alert v-if="lineWarning" type="warning" :closable="false" show-icon class="red-warning">
      {{ lineWarning }}
    </el-alert>
    <el-alert v-if="pendingMessage" type="error" :closable="false" show-icon class="red-warning">
      待处理，尚未入账：{{ pendingMessage }}
    </el-alert>

    <template #footer>
      <span class="dialog-footer">
        <el-button @click="close">取消</el-button>
        <el-button :loading="saving" @click="save(false)">保存红票</el-button>
        <el-button type="danger" :loading="saving" @click="save(true)">保存并红冲</el-button>
      </span>
    </template>
  </el-dialog>
</template>

<script setup>
import FlowGuidance from '../FlowGuidance.vue'
import { ref, reactive, computed, watch } from 'vue'
import { ElMessage } from 'element-plus'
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
const pendingMessage = ref('')

const form = reactive({
  original_invoice_id: null,
  change_type: 'return',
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

watch(() => props.modelValue, async (visible) => {
  if (visible) {
    reset()
    await loadOptions()
    if (props.invoice?.id) {
      form.original_invoice_id = props.invoice.id
      await loadOriginal(props.invoice.id)
    }
  }
})

function reset() {
  originalInvoice.value = null
  lineRows.value = []
  pendingMessage.value = ''
  form.original_invoice_id = null
  form.change_type = 'return'
  form.invoice_no = ''
  form.issue_date = ''
  form.change_date = ''
  form.reason = ''
}

async function loadOptions() {
  loadingOptions.value = true
  try {
    const response = await invoicesApi.getInvoices({ page_size: 100 })
    const items = response.items || []
    originalOptions.value = items.filter(row =>
      !isRedRow(row) && row.red_status !== 'full' && (row.items || []).length > 0
    )
  } catch (e) {
    handleError(e, { defaultMsg: '加载原蓝票失败', feedback: 'silent' })
  } finally {
    loadingOptions.value = false
  }
}

async function loadOriginal(id) {
  if (!id) {
    originalInvoice.value = null
    lineRows.value = []
    return
  }
  try {
    const response = await invoicesApi.getInvoice(id)
    originalInvoice.value = response
    lineRows.value = (response.items || []).map(item => buildLine(item))
    pendingMessage.value = ''
  } catch (e) {
    handleError(e, { defaultMsg: '加载原票明细失败' })
  }
}

function buildLine(item) {
  const row = {
    selected: false,
    original_invoice_item_id: item.id,
    product_id: item.product_id,
    product_name: item.product_name,
    original_quantity: item.quantity,
    applied_quantity: item.red_applied_quantity ?? 0,
    applied_with_tax: item.red_applied_with_tax ?? 0,
    remaining_quantity: item.remaining_quantity ?? item.quantity,
    remaining_without_tax: item.remaining_without_tax ?? Math.abs(Number(item.total_price || 0)),
    remaining_tax: item.remaining_tax ?? Math.abs(Number(item.tax_amount || 0)),
    remaining_with_tax: item.remaining_with_tax ?? Math.abs(Number(item.amount_with_tax || 0)),
    quantity: 0,
    amount_without_tax: 0,
    tax_amount: 0,
    amount_with_tax: 0,
  }
  applyDefaults(row)
  return row
}

function applyDefaults(row) {
  if (form.change_type === 'allowance') {
    row.quantity = 0
  } else {
    row.quantity = Number(row.remaining_quantity || 0)
  }
  row.amount_without_tax = Number((-Number(row.remaining_without_tax || 0)).toFixed(2))
  row.tax_amount = Number((-Number(row.remaining_tax || 0)).toFixed(2))
  row.amount_with_tax = Number((-Number(row.remaining_with_tax || 0)).toFixed(2))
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
  if (!form.original_invoice_id) {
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
    unit_price: String(row.unit_price ?? originalInvoice.value.items.find(it => it.id === row.original_invoice_item_id)?.unit_price ?? 0),
    tax_rate: String(originalInvoice.value.items.find(it => it.id === row.original_invoice_item_id)?.tax_rate ?? 0),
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

async function save(andReverse) {
  const payload = buildPayload()
  if (!payload) return
  saving.value = true
  try {
    const response = await invoicesApi.quickCreateInvoice(payload)
    const data = response.data?.data || response.data
    emit('saved', data)
    if (data.review_status === 'pending') {
      pendingMessage.value = data.review_reason || '需要人工核对'
      ElMessage.warning('红票已保存为待处理，尚未入账')
      return
    }
    if (andReverse) {
      await invoicesApi.reverseInvoice(form.original_invoice_id, form.reason || '红票录入')
      ElMessage.success('红票已入账')
    } else {
      ElMessage.success('红票已保存，尚未入账')
    }
    close()
  } catch (e) {
    handleError(e, { defaultMsg: '保存红票失败' })
  } finally {
    saving.value = false
  }
}

function isRedRow(row) {
  return !!row?.is_red_invoice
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
