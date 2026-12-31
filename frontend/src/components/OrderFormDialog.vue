<template>
  <el-dialog
    :model-value="visible"
    @update:model-value="$emit('update:visible', $event)"
    :title="isEdit ? `编辑${titleName}单` : `新建${titleName}单`"
    width="680px"
    destroy-on-close
  >
    <FlowGuidance data-testid="order-form-next" :title="isEdit ? '先核原单，再改确有变动的内容' : (showDate ? '先核验对象和日期，再逐行对商品' : '先核验对象，再逐行对商品')" check>
      <template v-if="saleEdit && lockReason">本单明细按下方关联原因锁定。只保存仍可编辑的内容。</template>
      <template v-else-if="isEdit && !form.items.length">请保留至少一行商品。要删除草稿，请回到列表选择删除。</template>
      <template v-else-if="saleEdit">按含税成交价核对每行；新增商品需要税率时按表单提示填写。收款不在这里登记。</template>
      <template v-else-if="showInvoiceFields">票号和类型照原发票填写；这张表不是登记实际收款的入口。</template>
      <template v-else>选对采购或销售对象，核对数量和合计。要查原单请回列表，不要重复新建。</template>
    </FlowGuidance>
    <el-form ref="formRef" :model="form" :rules="rules" label-width="80px">
      <!-- 客户/供应商 -->
      <el-form-item :label="partnerLabel" :prop="partnerField">
        <el-select
          v-if="partnerMode === 'select'"
          v-model="form[partnerField]"
          filterable clearable
          :placeholder="'选择' + partnerLabel"
          style="width:100%"
        >
          <el-option v-for="p in partners" :key="p.id" :label="p.name" :value="p.id" />
        </el-select>
        <el-select
          v-else
          :disabled="saleEdit && form.customerLocked"
          v-model="form[partnerField]"
          filterable allow-create default-first-option clearable
          :placeholder="'选择或输入' + partnerLabel + '名(可空=散客)'"
          style="width:100%"
          @change="$emit('partner-change', $event)"
        >
          <el-option v-for="p in partners" :key="p.id" :label="p.name" :value="p.name" />
        </el-select>
      </el-form-item>

      <!-- 日期 -->
      <el-form-item v-if="showDate && !isEdit" :label="term.dateLabel" :prop="term.dateFormField">
        <el-date-picker v-model="form[term.dateFormField]" type="date" placeholder="选择日期" format="YYYY-MM-DD" value-format="YYYY-MM-DD" style="width:100%" />
      </el-form-item>

      <!-- 税率 -->
      <el-form-item v-if="showTaxRate && (!isEdit || showTaxRateOnEdit)" label="税率" prop="tax_rate">
        <el-select v-model="form.tax_rate" style="width:100%">
          <el-option v-for="opt in TAX_RATE_OPTIONS" :key="opt.value" :label="opt.label" :value="opt.value" />
        </el-select>
      </el-form-item>

      <!-- 发票信息（销售创建走发票驱动，必填票号） -->
      <template v-if="showInvoiceFields">
        <el-form-item v-if="orderType === 'purchase' && !isEdit" label="采购用途" required prop="purpose">
          <el-select v-model="form.purpose" placeholder="请选择本次采购的实际用途" style="width:100%">
            <el-option v-for="opt in enumsStore.purchasePurposeOptions" :key="opt.value" :label="opt.label" :value="opt.value" />
          </el-select>
        </el-form-item>
        <el-form-item label="发票号码" required prop="invoice_no">
          <el-input v-model="form.invoice_no" placeholder="请输入发票号码" />
        </el-form-item>
        <el-form-item label="发票类型" required prop="invoice_type">
          <el-select v-model="form.invoice_type" style="width:100%">
            <el-option label="普通发票" value="ordinary" />
            <el-option label="专用发票" value="special" />
          </el-select>
        </el-form-item>
      </template>

      <!-- 开票通过发票模块管理，此处不暴露开关（BR-3：发票与销售单同步创建） -->
      <el-form-item v-if="false" label="是否开票">
        <el-switch v-model="form.has_invoice" />
      </el-form-item>

      <!-- 支付方式（仅采购） -->
      <el-form-item v-if="showPaymentMethod" label="支付方式">
        <el-select v-model="form.payment_method" style="width:100%">
          <el-option v-for="opt in enumsStore.paymentMethodOptions" :key="opt.value" :label="opt.label" :value="opt.value" />
        </el-select>
      </el-form-item>

      <el-form-item v-if="saleEdit && !lockReason && form.requiresTaxRate" label="适用税率">
        <el-select v-model="form.tax_rate" clearable placeholder="同商品沿用原税率，新增商品请选择适用税率">
          <el-option v-for="opt in TAX_RATE_OPTIONS" :key="opt.value" :label="opt.label" :value="opt.value" />
        </el-select>
      </el-form-item>
      <el-form-item v-if="!hidePaymentStatus" label="支付状态">
        <el-select v-model="form.payment_status" style="width:100%">
          <template v-if="!isEdit || useEnumsForPayment">
            <el-option v-for="opt in enumsStore.paymentStatusOptions" :key="opt.value" :label="opt.label" :value="opt.value" />
          </template>
          <template v-else>
            <el-option label="未支付" value="unpaid" />
            <el-option label="已支付" value="paid" />
          </template>
        </el-select>
      </el-form-item>

      <!-- 备注 -->
      <el-form-item label="备注">
        <el-input v-model="form.notes" type="textarea" :rows="2" />
      </el-form-item>

      <!-- 附件图片 -->
      <el-form-item label="附件图片">
        <ImageUpload v-if="form.id" :business-type="businessType" :record-id="form.id" :active="visible" />
        <DraftAttachmentPicker v-else :business-type="businessType" :active="visible" :model-value="draftAttachment"
          @update:model-value="$emit('update:draftAttachment',$event)" @busy="draftAttachmentBusy=$event" />
      </el-form-item>
    </el-form>

    <template v-if="lockReason">
      <el-alert :title="lockReason" type="info" :closable="false" show-icon />
      <el-table :data="form.items" size="small" border>
        <el-table-column prop="product_name" label="商品" />
        <el-table-column prop="quantity" label="数量" />
        <el-table-column prop="unit_price" label="不含税单价" />
      </el-table>
    </template>
    <OrderItemEditor
      v-else
      :gross="saleEdit"
      :items="form.items"
      :products="products"
      :show-stock="showStock"
      :show-custom-price="showCustomPrice && !saleEdit"
      :order-total="orderTotal"
      v-model:total-price="form.total_price"
      :title="itemsTitle"
      @product-change="onProductChange"
    />

    <div v-if="isEdit && form.items.length===0" style="margin-top:8px;color:var(--el-color-danger);font-size:12px">
      <el-icon><Warning /></el-icon> 请保留至少一行商品后再保存。
    </div>

    <!-- 操作反馈 -->
    <el-alert
      v-if="operationFeedback?.show"
      :type="operationFeedback.type"
      :title="operationFeedback.message"
      :closable="false"
      style="margin-top:12px"
    >
      <div v-if="operationFeedback.details?.length" style="margin-top:8px;font-size:12px">
        <div v-for="(detail, idx) in operationFeedback.details" :key="idx">
          {{ detail.label }}: <b>{{ detail.value }}</b>
        </div>
      </div>
      <el-button size="small" link @click="$emit('clear-feedback')" style="margin-top:8px">关闭</el-button>
    </el-alert>

    <template #footer>
      <el-button @click="$emit('update:visible', false)">取消</el-button>
      <el-button v-if="!isEdit" type="success" plain :disabled="draftAttachmentBusy" @click="$emit('save-and-new')">保存并新增</el-button>
      <el-button type="primary" :disabled="draftAttachmentBusy" @click="$emit('save')">{{ isEdit ? '保存修改' : confirmText }}</el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import FlowGuidance from './FlowGuidance.vue'
import { computed, ref } from 'vue'
import ImageUpload from './ImageUpload.vue'
import DraftAttachmentPicker from './DraftAttachmentPicker.vue'
import OrderItemEditor from './OrderItemEditor.vue'
import { useEnumsStore } from '../stores/enums'
import { TAX_RATE_OPTIONS } from '../constants/taxRates'
import { getOrderTerminology } from '../constants/terminology'

const enumsStore = useEnumsStore()
const draftAttachmentBusy=ref(false)

const props = defineProps({
  visible: Boolean,
  draftAttachment:{type:Object,default:null},
  isEdit: Boolean,
  form: { type: Object, required: true },
  products: { type: Array, default: () => [] },
  partners: { type: Array, default: () => [] },
  orderTotal: { type: Number, default: 0 },
  onProductChange: { type: Function, required: true },
  operationFeedback: { type: Object, default: null },

  orderType: { type: String, default: '' },
  titleName: { type: String, default: '' },
  partnerLabel: { type: String, default: '' },
  partnerMode: { type: String, default: 'select' },
  partnerField: { type: String, default: 'supplier_id' },
  showDate: { type: Boolean, default: false },
  showTaxRate: { type: Boolean, default: true },
  showTaxRateOnEdit: { type: Boolean, default: true },
  showPaymentMethod: { type: Boolean, default: false },
  showStock: { type: Boolean, default: false },
  showCustomPrice: { type: Boolean, default: false },
  useEnumsForPayment: { type: Boolean, default: true },
  showInvoiceFields: { type: Boolean, default: false },
  hidePaymentStatus: { type: Boolean, default: false },
  businessType: { type: String, default: 'purchase' },
  itemsTitle: { type: String, default: '' },
  confirmText: { type: String, default: '确认' }
})

const saleEdit = computed(() => props.isEdit && props.orderType === 'sale')
const lockReason = computed(() => saleEdit.value ? props.form.lockReason : '')

const term = computed(() => {
  if (props.orderType) {
    return getOrderTerminology(props.orderType)
  }
  // 兼容旧调用：从传入的 props 构造一个最小 terminology
  return {
    orderLabel: props.titleName ? `${props.titleName}单` : '订单',
    partnerLabel: props.partnerLabel,
    dateLabel: '日期',
    dateFormField: 'business_date',
    confirmText: props.confirmText,
  }
})

// GT-D09：字段级错误由 el-form :rules 呈现，不再只靠全局 toast
const formRef = ref(null)
const rules = computed(() => {
  const r = {}
  if (props.orderType === 'purchase') {
    r[props.partnerField] = [{ required: true, message: `请选择${props.partnerLabel || '供应商'}`, trigger: 'change' }]
  }
  if (props.showDate && !props.isEdit) {
    r[term.value.dateFormField] = [{ required: true, message: `请选择${term.value.dateLabel}`, trigger: 'change' }]
  }
  if (props.showTaxRate && (!props.isEdit || props.showTaxRateOnEdit)) {
    r.tax_rate = [{ required: true, message: '请选择税率', trigger: 'change' }]
  }
  if (props.showInvoiceFields) {
    if (props.orderType === 'purchase' && !props.isEdit) {
      r.purpose = [{ required: true, message: '请选择本次采购的实际用途', trigger: 'change' }]
    }
    r.invoice_no = [{ required: true, message: '请输入发票号码', trigger: 'blur' }]
    r.invoice_type = [{ required: true, message: '请选择发票类型', trigger: 'change' }]
  }
  return r
})

async function validate() {
  if (!formRef.value) return true
  try {
    const result = await formRef.value.validate()
    return result !== false
  } catch {
    return false
  }
}

defineExpose({ validate, rules })

defineEmits(['update:visible', 'update:draftAttachment', 'save', 'save-and-new', 'partner-change', 'clear-feedback'])
</script>

<style scoped></style>
