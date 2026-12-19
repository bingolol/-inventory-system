<template>
  <div class="invoices-container">
    <el-card shadow="never">
      <template #header>
        <PageHeader title="发票管理" description="按方向和期间找原票。红字发票用于处理原蓝票，不是普通采购或销售开票入口。">
          <template #actions>
            <el-button @click="openRedDialog()">红字发票</el-button>
          </template>
        </PageHeader>
      </template>

      <FilterBar hint="先选方向建立查询范围；采购或销售的日常录入从对应业务页面开始。" @search="search" @reset="resetFilters">
        <el-form :inline="true" :model="filters" class="inline-filter-form">
          <el-form-item label="方向" class="filter-item">
            <el-select v-model="filters.direction" placeholder="全部" clearable>
              <el-option v-for="opt in enumsStore.invoiceDirectionOptions" :key="opt.value" :label="opt.label" :value="opt.value" />
            </el-select>
          </el-form-item>
          <el-form-item label="类型" class="filter-item">
            <el-select v-model="filters.invoice_type" placeholder="全部" clearable>
              <el-option v-for="opt in enumsStore.invoiceTypeOptions" :key="opt.value" :label="opt.label" :value="opt.value" />
            </el-select>
          </el-form-item>
          <el-form-item label="年份" class="filter-item">
            <el-select v-model="filters.year" placeholder="全部" clearable>
              <el-option v-for="year in years" :key="year" :label="year" :value="year" />
            </el-select>
          </el-form-item>
          <el-form-item label="季度" class="filter-item">
            <el-select v-model="filters.quarter" placeholder="全部" clearable>
              <el-option label="第一季度" value="1" />
              <el-option label="第二季度" value="2" />
              <el-option label="第三季度" value="3" />
              <el-option label="第四季度" value="4" />
            </el-select>
          </el-form-item>
          <el-form-item label="认证状态" class="filter-item">
            <el-select v-model="filters.certification_status" placeholder="全部" clearable>
              <el-option v-for="opt in enumsStore.certificationStatusOptions" :key="opt.value" :label="opt.label" :value="opt.value" />
            </el-select>
          </el-form-item>
        </el-form>
      </FilterBar>

      <InvoiceTaxStats
        :output-tax="taxStats.outputTax"
        :input-tax="taxStats.inputTax"
        :tax-payable="taxStats.taxPayable"
      />

      <InvoiceList
        :invoices="list"
        :loading="loading"
        :status="status"
        :summary="summary"
        :highlight-id="highlightInvoiceId"
        @preview-pdf="previewPdf"
        @preview-image="previewImage"
        @edit="openEditDialog"
        @create-red="openRedDialog"
        @view-original="openOriginal"
        @certify="handleCertify"
        @uncertify="handleUncertify"
        @retry="loadInvoices"
      />

      <div class="pagination-bar">
        <el-pagination
          v-model:current-page="pagination.page.value"
          v-model:page-size="pagination.pageSize.value"
          :total="pagination.total.value"
          :page-sizes="[10, 20, 50, 100]"
          layout="total, sizes, prev, pager, next"
          @current-change="loadInvoices"
          @size-change="pagination.onSizeChange"
        />
      </div>
    </el-card>

    <InvoiceFormDialog
      v-model="dialogVisible"
      :invoice="editingInvoice"
      @submit="handleSubmit"
    />

    <RedInvoiceDialog
      v-model="redDialogVisible"
      :invoice="redSourceInvoice"
      @saved="handleRedSaved"
    />

    <el-dialog v-model="originalVisible" title="原发票详情" width="min(1000px, calc(100vw - 32px))">
      <div v-if="originalInvoice" class="original-invoice-review">
        <header class="original-invoice-head">
          <h3>原票还能冲多少？</h3>
          <p>这里只查看原票，不会红冲。</p>
        </header>
        <dl class="original-summary">
          <div><dt>发票号码</dt><dd>{{ originalInvoice.invoice_no }}</dd></div>
          <div><dt>开票日期</dt><dd>{{ formatDate(originalInvoice.issue_date) }}</dd></div>
          <div class="original-counterparty"><dt>交易对方</dt><dd>{{ originalInvoice.counterparty_name || '—' }}</dd></div>
        </dl>
        <dl class="original-amounts">
          <div><dt>已红冲</dt><dd>{{ originalMoney(originalInvoice.red_applied_with_tax, true) }}</dd></div>
          <div><dt>剩余可冲</dt><dd class="original-remaining">{{ originalMoney(originalInvoice.remaining_with_tax, true) }}</dd></div>
        </dl>
        <p v-if="originalInvoice.red_pending_count" class="original-draft-note">
          另有 {{ originalInvoice.red_pending_count }} 张红票草稿。草稿未入账，不计入已红冲金额。
        </p>
        <el-table :data="originalInvoice.items" size="small" border class="original-lines">
          <el-table-column label="行号" width="60" align="center">
            <template #default="{ $index }">{{ $index + 1 }}</template>
          </el-table-column>
          <el-table-column label="商品" min-width="140">
            <template #default="{ row }">{{ row.product_name || `商品#${row.product_id}` }}</template>
          </el-table-column>
          <el-table-column prop="quantity" label="数量" width="70" align="right" />
          <el-table-column label="不含税" width="110" align="right">
            <template #default="{ row }">{{ formatMoney(row.total_price) }}</template>
          </el-table-column>
          <el-table-column label="税额" width="100" align="right">
            <template #default="{ row }">{{ formatMoney(row.tax_amount) }}</template>
          </el-table-column>
          <el-table-column label="含税" width="110" align="right">
            <template #default="{ row }">{{ formatMoney(row.amount_with_tax) }}</template>
          </el-table-column>
          <el-table-column label="已红冲" width="120" align="right">
            <template #default="{ row }">{{ originalMoney(row.red_applied_with_tax) }}</template>
          </el-table-column>
          <el-table-column label="剩余可冲" width="120" align="right">
            <template #default="{ row }">{{ originalMoney(row.remaining_with_tax) }}</template>
          </el-table-column>
        </el-table>
      </div>
    </el-dialog>

    <el-dialog v-model="pdfVisible" title="PDF预览" width="800px">
      <FlowGuidance title="仅查看原始 PDF">
        可对照号码、日期和价税；预览不会认证、修改、红冲或入账。
      </FlowGuidance>
      <iframe :src="pdfUrl" title="发票 PDF 原件" class="invoice-original-frame" />
    </el-dialog>

    <el-dialog v-model="imagePreviewVisible" title="图片预览" width="min(640px, calc(100vw - 24px))">
      <FlowGuidance title="核对这张票的原始图片">
        发票号码：{{ imagePreviewInvoiceNo }}。这里只查看图片，不修改发票。
      </FlowGuidance>
      <el-image v-if="imagePreviewUrl" :src="imagePreviewUrl" :alt="`发票 ${imagePreviewInvoiceNo} 的附件`"
        style="width:100%;" fit="contain" />
    </el-dialog>
  </div>
</template>

<script setup>
import FlowGuidance from '../components/FlowGuidance.vue'
import { ref, watch, onMounted } from 'vue'
import { useRoute } from 'vue-router'
import { validGuidePeriod } from '../utils/taxGuideContext'
import { ElMessage, ElMessageBox } from 'element-plus'
import invoicesApi from '../api/invoices'
import { fromTaxReport } from '../api/invoices'
import { resolveImageUrl, handleError, baseURL } from '../api/index'
import { formatMoney, formatDate } from '../utils/format'
import { currentYear, currentQuarter, generateYears, today } from '../utils/date'
import { useEnumsStore } from '../stores/enums'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { useList } from '../composables/useList'
import PageHeader from '../components/PageHeader.vue'
import FilterBar from '../components/FilterBar.vue'
import InvoiceTaxStats from '../components/invoices/InvoiceTaxStats.vue'
import InvoiceList from '../components/invoices/InvoiceList.vue'
import InvoiceFormDialog from '../components/invoices/InvoiceFormDialog.vue'
import RedInvoiceDialog from '../components/invoices/RedInvoiceDialog.vue'

const enumsStore = useEnumsStore()
const route = useRoute()
const fromGuide = validGuidePeriod(route.query.guidePeriod)

// 待办直达：/invoices?invoice_no=<no>&direction=in。后端 GET /api/invoices 没有
// invoice_no 精确参数（routers/invoices.py get_invoices 只收 direction/invoice_type/
// year/quarter/certification_status 与分页），所以 direction 进筛选、发票号由前端在
// 首屏列表里定位高亮；定位失败显式警告，不静默。
const queryDirection = route.query.direction
const focusInvoiceNo = typeof route.query.invoice_no === 'string' && route.query.invoice_no.trim()
  ? route.query.invoice_no.trim() : ''

const defaultFilters = {
  direction: (fromGuide || focusInvoiceNo) && (queryDirection === 'in' || queryDirection === 'out') ? queryDirection : '',
  invoice_type: '',
  year: fromGuide ? Number(route.query.guidePeriod.slice(0, 4)) : '',
  quarter: fromGuide ? String(Math.ceil(Number(route.query.guidePeriod.slice(5)) / 3)) : '',
  certification_status: ''
}

const { list, loading, status, filters, pagination, summary, loadData } = useList({
  api: invoicesApi,
  method: 'getInvoices',
  defaultFilters,
  buildParams: (f) => {
    const params = {}
    for (const [key, value] of Object.entries(f)) {
      if (value !== '' && value !== null && value !== undefined) {
        params[key] = value
      }
    }
    return params
  },
  onError: (e) => handleError(e, { defaultMsg: '获取发票列表失败，请检查筛选条件是否正确', feedback: 'silent' })
})

const years = generateYears(-2, 2)

const highlightInvoiceId = ref(null)
let locatedInvoiceNo = null
// 触发时机：列表每次加载完都尝试（首次进入时参数已在、列表还没回来）；
// 定位按参数值只消费一次——翻页/重查不重复警告，重新带参进入才重试
watch([list, () => route.query.invoice_no], () => {
  const no = typeof route.query.invoice_no === 'string' ? route.query.invoice_no.trim() : ''
  if (!no || no === locatedInvoiceNo) return
  locatedInvoiceNo = no
  const row = list.value.find(item => String(item.invoice_no) === no)
  if (!row) {
    ElMessage.warning(`待定位的发票 ${no} 不在当前列表，可能不在当前页或已删除；请核对方向、期间筛选后翻页查找。`)
    return
  }
  highlightInvoiceId.value = row.id
})

// 加载前与缺证都保持 null：0 是真实值（确实没有税额），不能拿它当占位
const taxStats = ref({
  outputTax: null,
  inputTax: null,
  taxPayable: null
})

async function fetchTaxStats() {
  try {
    const year = filters.value.year || currentYear()
    const quarter = filters.value.quarter || currentQuarter()
    const res = fromTaxReport(await invoicesApi.getTaxReport(year, quarter))
    // 缺证一律 null：`|| 0` 会把「没取到」显示成真实 0
    taxStats.value = {
      outputTax: res.output_tax,
      inputTax: res.input_tax,
      taxPayable: res.tax_payable == null ? null : Number(res.tax_payable)
    }
  } catch (e) {
    handleError(e, { defaultMsg: '获取税务统计失败，请检查本期是否有发票数据', feedback: 'silent' })
  }
}

async function loadInvoices() {
  await loadData()
  await fetchTaxStats()
}

function search() {
  pagination.resetPage()
  loadInvoices()
}

function resetFilters() {
  filters.value = { ...defaultFilters }
  pagination.resetPage()
  loadInvoices()
}

const dialogVisible = ref(false)
const editingInvoice = ref(null)

function openEditDialog(row) {
  editingInvoice.value = row
  dialogVisible.value = true
}

async function handleSubmit({ id, payload }) {
  try {
    await invoicesApi.updateInvoice(id, payload)
    ElMessage.success('发票已更新')
    dialogVisible.value = false
    loadInvoices()
  } catch (error) {
    handleError(error, { defaultMsg: '保存发票失败，请检查输入数据是否正确' })
  }
}

const redDialogVisible = ref(false)
const redSourceInvoice = ref(null)

function openRedDialog(row = null) {
  redSourceInvoice.value = row && row.id ? row : null
  redDialogVisible.value = true
}

function handleRedSaved() {
  loadInvoices()
}

const originalVisible = ref(false)
const originalInvoice = ref(null)
function originalMoney(value, currency = false) {
  if (value === null || value === undefined || value === '') return '—'
  return (currency ? '¥' : '') + formatMoney(value)
}

async function openOriginal(invoiceId) {
  if (!invoiceId) return
  try {
    originalInvoice.value = await invoicesApi.getInvoice(invoiceId)
    originalVisible.value = true
  } catch (error) {
    handleError(error, { defaultMsg: '加载原发票详情失败' })
  }
}

async function handleCertify(row) {
  try {
    // GT-D03：认证日期是用户确认的税务事实，必须显式录入，不能由前端留空
    const { value } = await ElMessageBox.prompt(
      [
        `发票号码：${row.invoice_no}`,
        '请填在增值税发票综合服务平台实际确认用途的日期。',
        '这里只记录认证，不会替你在平台办理。',
      ].join('\n'),
      '记录这张票的认证日期',
      {
        confirmButtonText: '保存认证日期',
        cancelButtonText: '先核对日期',
        inputValue: today(),
        inputPattern: /^\d{4}-\d{2}-\d{2}$/,
        inputErrorMessage: '请输入 YYYY-MM-DD 格式的日期'
      }
    )
    await invoicesApi.certifyInvoice(row.id, value)
    ElMessage.success('认证成功')
    loadInvoices()
  } catch (error) {
    if (error !== 'cancel') {
      handleError(error, { defaultMsg: '认证发票失败，请检查发票认证状态' })
    }
  }
}

async function handleUncertify(row) {
  try {
    await ElMessageBox.confirm(
      [
        `发票号码：${row.invoice_no}`,
        '目标状态：待认证。这里不撤销平台上的操作，也不红冲或删除发票。',
      ].join('\n'),
      '取消这张票的认证记录？',
      { type: 'warning', confirmButtonText: '恢复待认证', cancelButtonText: '保留已认证' },
    )
    await invoicesApi.updateInvoice(row.id, { certification_status: 'pending' })
    ElMessage.success('已取消认证')
    loadInvoices()
  } catch (error) {
    if (error !== 'cancel') {
      handleError(error, { defaultMsg: '取消认证失败' })
    }
  }
}

const pdfVisible = ref(false)
const pdfUrl = ref('')
const imagePreviewVisible = ref(false)
const imagePreviewUrl = ref('')
const imagePreviewInvoiceNo = ref('')

function previewPdf(id) {
  pdfUrl.value = `${baseURL}/invoices/${id}/pdf`
  pdfVisible.value = true
}

function previewImage(row) {
  imagePreviewInvoiceNo.value = row.invoice_no
  imagePreviewUrl.value = resolveImageUrl(row.image_url)
  imagePreviewVisible.value = true
}

useAccountAwareData(loadInvoices)
onMounted(() => {
  enumsStore.fetchEnums()
})
</script>

<style scoped>
.invoice-original-frame { display: block; width: 100%; height: min(500px, 62vh); border: 0; }
.filter-item {
  margin-bottom: 0;
}
.pagination-bar {
  margin-top: 16px;
  display: flex;
  justify-content: flex-end;
}
.original-invoice-head { display: flex; align-items: baseline; flex-wrap: wrap; gap: var(--spacing-1) var(--spacing-3); }
.original-invoice-head h3 { margin: 0; font-size: 17px; }
.original-invoice-head p { margin: 0; color: var(--text-secondary); }
.original-summary, .original-amounts {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--spacing-1) var(--spacing-4);
  margin: var(--spacing-2) 0;
}
.original-summary div { display: grid; grid-template-columns: 6em minmax(0, 1fr); gap: var(--spacing-2); line-height: 1.5; }
.original-counterparty { grid-column: 1 / -1; }
.original-summary dt, .original-amounts dt { color: var(--text-secondary); }
.original-summary dd, .original-amounts dd { margin: 0; font-weight: 600; overflow-wrap: anywhere; }
.original-amounts {
  background: var(--bg-elevated);
  border: 1px solid var(--border-light);
  border-radius: var(--radius-sm);
  padding: var(--spacing-2) var(--spacing-3);
}
.original-amounts dd { font-variant-numeric: tabular-nums; }
.original-remaining { color: var(--primary-dark); }
.original-draft-note { margin-block: var(--spacing-2) var(--spacing-3); color: var(--text-secondary); line-height: 1.55; }
.original-lines :deep(td.is-right .cell) { white-space: nowrap; font-variant-numeric: tabular-nums; }
@media (max-width: 760px) {
  .original-summary { grid-template-columns: minmax(0, 1fr); }
}
</style>
