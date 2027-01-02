<template>
  <el-dialog
    :model-value="modelValue"
    @update:model-value="$emit('update:modelValue', $event)"
    @close="close"
    :close-on-click-modal="true"
    :title="isEdit ? '编辑发票' : '新增发票'"
    width="600px"
  >
    <FlowGuidance data-testid="invoice-data-next" :title="isEdit ? '先对照原票，再更正票面' : '先照原票录入，再核对金额方式'" check>
      价税合计和不含税是不同录法。多税率票按原票核真实整票税额；需要红冲请使用专用红字入口。
    </FlowGuidance>
    <el-form :model="invoiceForm" label-width="100px">
      <el-form-item label="发票号码" required>
        <el-input v-model="invoiceForm.invoice_no" placeholder="请输入发票号码" />
      </el-form-item>
      <el-form-item label="方向" required>
        <el-select v-model="invoiceForm.direction" placeholder="请选择方向">
          <el-option v-for="opt in enumsStore.invoiceDirectionOptions" :key="opt.value" :label="opt.label" :value="opt.value" />
        </el-select>
      </el-form-item>
      <el-form-item label="类型" required>
        <el-select v-model="invoiceForm.invoice_type" placeholder="请选择类型">
          <el-option v-for="opt in enumsStore.invoiceTypeOptions" :key="opt.value" :label="opt.label" :value="opt.value" />
        </el-select>
      </el-form-item>
      <el-form-item label="对方名称" required>
        <el-input v-model="invoiceForm.counterparty_name" placeholder="请输入对方名称" />
      </el-form-item>
      <el-form-item label="开票日期" required>
        <el-date-picker v-model="invoiceForm.issue_date" type="date" placeholder="请选择日期" style="width: 100%" />
      </el-form-item>
      <el-form-item label="金额录入方式" required>
        <el-radio-group v-model="amountInputType">
          <el-radio value="价税合计" label="价税合计">价税合计</el-radio>
          <el-radio value="不含税金额" label="不含税金额">不含税金额</el-radio>
        </el-radio-group>
      </el-form-item>
      <el-form-item v-if="amountInputType === '价税合计'" label="价税合计" required>
        <el-input v-model.number="invoiceForm.amount_with_tax" placeholder="请输入价税合计" />
      </el-form-item>
      <el-form-item v-else label="不含税金额" required>
        <el-input v-model.number="invoiceForm.amount_without_tax" placeholder="请输入不含税金额" />
      </el-form-item>
      <el-form-item label="税率">
        <el-select v-model.number="invoiceForm.tax_rate" placeholder="单税率填写；多税率可留空" clearable>
          <el-option v-for="opt in TAX_RATE_OPTIONS" :key="opt.value" :label="opt.label" :value="opt.value" />
        </el-select>
        <span v-if="isMultiRate" class="multi-rate-hint">多税率</span>
      </el-form-item>
      <el-form-item v-if="isMultiRate" label="整票税额" required>
        <el-input v-model.number="invoiceForm.tax_amount" placeholder="多税率票请按票面填写整票税额" />
      </el-form-item>
      <el-form-item label="PDF上传">
        <el-upload
          class="upload-demo"
          :http-request="uploadPdf"
          :on-success="handleUploadSuccess"
          :on-error="handleUploadError"
          :before-upload="beforeUpload"
        >
          <el-button type="primary">点击上传</el-button>
          <template #tip>
            <div class="el-upload__tip">只能上传 PDF 文件</div>
          </template>
        </el-upload>
      </el-form-item>
      <el-form-item label="附件图片">
        <ImageUpload business-type="invoice" :record-id="recordId" :active="modelValue" />
      </el-form-item>
      <el-form-item label="备注">
        <el-input v-model="invoiceForm.notes" type="textarea" placeholder="请输入备注" />
      </el-form-item>
    </el-form>
    <template #footer>
      <span class="dialog-footer">
        <el-button @click="close">取消</el-button>
        <el-button type="primary" @click="save">保存</el-button>
      </span>
    </template>
  </el-dialog>
</template>

<script setup>
import FlowGuidance from '../FlowGuidance.vue'
import { ref, computed, watch, onMounted } from 'vue'
import {createLedgerScope} from '../../utils/ledgerScope'
import { ElMessage } from 'element-plus'
import invoicesApi, { deriveAmounts } from '../../api/invoices'
import api from '../../api/index'
import { calculateInvoiceAmounts } from '../../utils/invoiceCalc'
import { handleError } from '../../utils/errorHandler'
import ImageUpload from '../ImageUpload.vue'
import { useEnumsStore } from '../../stores/enums'
import { TAX_RATE_OPTIONS } from '../../constants/taxRates'

const props = defineProps({
  modelValue: { type: Boolean, required: true },
  invoice: { type: Object, default: null }
})

const emit = defineEmits(['update:modelValue', 'submit'])

const enumsStore=useEnumsStore()
const authority=createLedgerScope()
let scope=null
const saving=ref(false)
const valid=()=>props.modelValue&&scope?.verified&&scope.writable&&authority.same(scope)
watch(authority.key,()=>{scope=null;emit('update:modelValue',false)},{flush:'sync'})

const isEdit = computed(() => !!props.invoice)
const recordId = computed(() => props.invoice?.id || 0)
async function uploadPdf(request) {
  if(!valid())throw Error('原票授权已变化')
  const original=scope
  const data = new FormData()
  data.append('file', request.file)
  const response = await api.post('/invoices/upload',data,original.api)
  if(!valid()||scope!==original)throw Error('原票授权已变化')
  return response
}

const amountInputType = ref('价税合计')

const defaultForm = () => ({
  invoice_no: '',
  direction: 'out',
  invoice_type: 'ordinary',
  tax_rate: null,
  amount_without_tax: 0,
  tax_amount: null,
  amount_with_tax: 0,
  counterparty_name: '',
  issue_date: '',
  certification_status: '',
  pdf_path: '',
  notes: '',
  // is_red_invoice 必填（T4 删了声明层默认）。本弹窗只录蓝字发票，红字走 RedInvoiceDialog；
  // 编辑红票时由 resetForm 带入原值，不在此处臆断。
  is_red_invoice: false
})

const invoiceForm = ref(defaultForm())

const isMultiRate = computed(() =>
  invoiceForm.value.tax_rate === null
  || invoiceForm.value.tax_rate === undefined
  || invoiceForm.value.tax_rate === ''
)

watch(() => props.modelValue, (visible) => {
  if (visible) {
    resetForm()
  }
})

watch(() => props.invoice, () => {
  if (props.modelValue) {
    resetForm()
  }
})

onMounted(() => {
  if (props.modelValue) {
    resetForm()
  }
})

function resetForm() {
  scope=authority.capture()
  if (props.invoice) {
    invoiceForm.value = {
      invoice_no: props.invoice.invoice_no,
      direction: props.invoice.direction,
      invoice_type: props.invoice.invoice_type,
      tax_rate: props.invoice.tax_rate == null ? null : Number(props.invoice.tax_rate),
      amount_without_tax: Number(props.invoice.amount_without_tax) || 0,
      tax_amount: Number(props.invoice.tax_amount) || 0,
      amount_with_tax: Number(props.invoice.amount_with_tax) || 0,
      counterparty_name: props.invoice.counterparty_name,
      issue_date: props.invoice.issue_date ? new Date(props.invoice.issue_date) : '',
      pdf_path: props.invoice.pdf_path || '',
      notes: props.invoice.notes || '',
      certification_status: props.invoice.certification_status,
      is_red_invoice: !!props.invoice.is_red_invoice
    }
    amountInputType.value = '价税合计'
  } else {
    invoiceForm.value = defaultForm()
    amountInputType.value = '价税合计'
  }
}

function close() {
  emit('update:modelValue', false)
}

async function save() {
  // 金额推导失败（网络/校验）时行内提示并中止，不带着旧值或零值继续提交
  if(!valid()||saving.value||!isEdit.value)return
  const original=scope,id=props.invoice?.id
  let payload
  saving.value=true
  try {
    payload = await buildPayload()
  } catch (e) {
    if(valid())handleError(e, { defaultMsg: '金额推导失败，请检查票面金额和税率后重试' })
    return
  }finally{saving.value=false}
  if(!payload||!valid()||scope!==original||props.invoice?.id!==id)return
  emit('submit',{id,payload,binding:original})
}

async function buildPayload() {
  const form = { ...invoiceForm.value }
  if (!isEdit.value) {
    if (isMultiRate.value) {
      const result = await calculateMultiRateAmounts(form, amountInputType.value)
      if (!result) return null
      Object.assign(form, result)
      form.tax_rate = null
    } else {
      const result = await calculateInvoiceAmounts(
        form.amount_with_tax,
        form.amount_without_tax,
        form.tax_rate,
        amountInputType.value
      )
      form.amount_without_tax = result.amount_without_tax
      form.tax_amount = result.tax_amount
      form.amount_with_tax = result.amount_with_tax
    }
  }
  return form
}

async function calculateMultiRateAmounts(form, mode) {
  const taxAmount = form.tax_amount
  if (taxAmount === '' || taxAmount === null || taxAmount === undefined) {
    ElMessage.warning('多税率发票请填写整票税额')
    return null
  }
  const tax = Number(taxAmount)
  if (!Number.isFinite(tax) || tax < 0) {
    ElMessage.warning('整票税额不能为负数')
    return null
  }
  let line
  if (mode === '价税合计') {
    const gross = Number(form.amount_with_tax)
    if (!Number.isFinite(gross) || gross <= 0 || tax > gross) {
      ElMessage.warning('请填写正确的价税合计与整票税额')
      return null
    }
    line = { mode: '票面税额', amount_with_tax: gross, tax_amount: tax }
  } else {
    const net = Number(form.amount_without_tax)
    if (!Number.isFinite(net) || net <= 0) {
      ElMessage.warning('请填写正确的不含税金额')
      return null
    }
    line = { mode: '含税合成', amount_without_tax: net, tax_amount: tax }
  }
  try {
    const response = await deriveAmounts([line])
    const result = Array.isArray(response?.results) && response.results.length === 1 ? response.results[0] : null
    // Axios already unwraps the HTTP body; derive-amounts returns {results}.
    // Never treat null/empty/missing amounts as confirmed numeric zero.
    const money = ['amount_without_tax','tax_amount','amount_with_tax']
    if (!result || !money.every(key => {
      const value=result[key]
      return (typeof value==='number'||(typeof value==='string'&&value.trim()!==''))&&Number.isFinite(Number(value))
    })) {
      ElMessage.warning('金额推导失败，请检查票面金额和税额')
      return null
    }
    return {
      amount_without_tax: Number(result.amount_without_tax),
      tax_amount: Number(result.tax_amount),
      amount_with_tax: Number(result.amount_with_tax),
    }
  } catch (error) {
    handleError(error, { defaultMsg: '金额推导失败，请检查票面金额和税额' })
    return null
  }
}

function handleUploadSuccess(response) {
  if(!valid())return
  invoiceForm.value.pdf_path = response.pdf_path
}

function handleUploadError(err) {
  handleError(err, { defaultMsg: '上传失败，请重试' })
}

function beforeUpload(file) {
  const isPDF = file.type === 'application/pdf'
  if (!isPDF) {
    ElMessage.warning('只能上传 PDF 文件!')
  }
  return isPDF
}
</script>

<style scoped>
.multi-rate-hint {
  margin-left: 8px;
  color: var(--text-secondary);
  font-size: 12px;
}
</style>
