<template>
  <div class="intake-container">
    <el-card shadow="never">
      <template #header>
        <PageHeader title="资料收件箱">
          <template #actions>
            <el-upload
              :http-request="uploadFile"
              :before-upload="beforeUpload"
              :show-file-list="false"
              multiple
              accept=".pdf,.png,.jpg,.jpeg,.webp"
            >
              <el-button type="primary" :loading="uploading">上传资料</el-button>
            </el-upload>
          </template>
        </PageHeader>
      </template>

      <FilterBar @search="search" @reset="resetFilters">
        <el-form :inline="true" :model="filters" class="inline-filter-form">
          <el-form-item label="状态" class="filter-item">
            <el-select v-model="filters.status" placeholder="全部" clearable>
              <el-option label="待补全" value="pending" />
              <el-option label="已关联" value="linked" />
              <el-option label="已入账" value="posted" />
            </el-select>
          </el-form-item>
          <el-form-item label="关键字" class="filter-item">
            <el-input v-model="filters.keyword" placeholder="票号 / 对方 / 文件名" clearable />
          </el-form-item>
        </el-form>
      </FilterBar>

      <details v-if="uploadResults.length" open data-testid="upload-results" aria-live="polite" class="upload-results">
        <summary>本次上传结果（逐份处理）</summary>
        <ul><li v-for="item in uploadResults" :key="item.uid">{{ item.name }}：{{ item.message }}</li></ul>
      </details>
      <el-table data-testid="intake-table" :data="list" v-loading="loading" empty-text="还没有收件资料，可多选上传PDF或图片原件">
        <el-table-column label="原件" min-width="150">
          <template #default="{ row }">{{ row.original_filename || '—' }}</template>
        </el-table-column>
        <el-table-column label="票号" min-width="140">
          <template #default="{ row }">{{ row.invoice_no || '—' }}</template>
        </el-table-column>
        <el-table-column label="方向" width="90">
          <template #default="{ row }">{{ directionText(row.direction) }}</template>
        </el-table-column>
        <el-table-column label="开票日期" width="120">
          <template #default="{ row }">{{ dateText(row.issue_date) }}</template>
        </el-table-column>
        <el-table-column label="对方" min-width="140">
          <template #default="{ row }">{{ row.counterparty_name || '—' }}</template>
        </el-table-column>
        <el-table-column label="价税合计" width="120" align="right">
          <template #default="{ row }">{{ moneyText(row.amount_with_tax) }}</template>
        </el-table-column>
        <el-table-column label="状态" width="100">
          <template #default="{ row }">
            <el-tag :type="statusType(row.status)">{{ statusText(row.status) }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="本机提取" min-width="140">
          <template #default="{ row }">{{ extractionText(row.extraction) }}</template>
        </el-table-column>
        <el-table-column label="缺失项" min-width="200">
          <template #default="{ row }">
            <span v-if="row.missing_fields.length" class="missing">
              {{ row.missing_fields.map(fieldText).join('、') }}
            </span>
            <span v-else class="complete">已齐备</span>
          </template>
        </el-table-column>
        <el-table-column label="关联发票" width="110">
          <template #default="{ row }">{{ row.invoice_id ? `#${row.invoice_id}` : '—' }}</template>
        </el-table-column>
        <el-table-column label="操作" width="230" fixed="right">
          <template #default="{ row }">
            <el-button link :disabled="!row.file_path" @click="previewFile(row)">原件</el-button>
            <el-button link :disabled="row.status !== 'pending'" @click="openDraft(row)">补全</el-button>
            <el-button
              link
              type="primary"
              :disabled="row.status !== 'pending' || row.missing_fields.length > 0"
              @click="postRow(row)"
            >确认入账</el-button>
          </template>
        </el-table-column>
      </el-table>

      <div class="pagination-bar">
        <el-pagination
          v-model:current-page="page"
          v-model:page-size="pageSize"
          :total="total"
          :page-sizes="[10, 20, 50, 100]"
          layout="total, sizes, prev, pager, next"
          @current-change="loadIntakes"
          @size-change="loadIntakes"
        />
      </div>
    </el-card>

    <el-dialog v-model="draftVisible" title="补全票面信息" width="min(900px, calc(100vw - 32px))">
      <IntakeExtraction v-if="draftExtraction" :result="draftExtraction" @apply="applyCandidates" />
      <el-button v-if="draftHasFile" :loading="extracting" class="reextract" @click="reextract">重新提取候选</el-button>
      <el-form :model="draftForm" label-width="100px">
        <el-form-item label="发票号码" required>
          <el-input v-model="draftForm.invoice_no" placeholder="按票面填写真实票号" />
        </el-form-item>
        <el-form-item label="方向" required>
          <el-select v-model="draftForm.direction" placeholder="请选择">
            <el-option v-for="opt in enumsStore.invoiceDirectionOptions" :key="opt.value" :label="opt.label" :value="opt.value" />
          </el-select>
        </el-form-item>
        <el-form-item label="发票类型" required>
          <el-select v-model="draftForm.invoice_type" placeholder="请选择">
            <el-option v-for="opt in enumsStore.invoiceTypeOptions" :key="opt.value" :label="opt.label" :value="opt.value" />
          </el-select>
        </el-form-item>
        <el-form-item label="对方名称" required>
          <el-input v-model="draftForm.counterparty_name" placeholder="按票面填写" />
        </el-form-item>
        <el-form-item label="销方名称">
          <el-input v-model="draftForm.seller_name" placeholder="按票面填写" />
        </el-form-item>
        <el-form-item label="买方名称">
          <el-input v-model="draftForm.buyer_name" placeholder="按票面填写" />
        </el-form-item>
        <el-form-item label="开票日期" required>
          <el-date-picker
            v-model="draftForm.issue_date"
            type="date"
            value-format="YYYY-MM-DD"
            placeholder="按票面选择"
            style="width: 100%"
          />
        </el-form-item>
        <el-form-item label="税率" required>
          <el-select v-model.number="draftForm.tax_rate" placeholder="请选择税率">
            <el-option v-for="opt in TAX_RATE_OPTIONS" :key="opt.value" :label="opt.label" :value="opt.value" />
          </el-select>
        </el-form-item>
        <el-form-item label="价税合计" required>
          <el-input v-model.number="draftForm.amount_with_tax" placeholder="按票面填写" />
        </el-form-item>
        <el-form-item label="税额" required>
          <el-input v-model.number="draftForm.tax_amount" placeholder="按票面填写，系统不推导" />
        </el-form-item>
        <el-form-item label="备注">
          <el-input v-model="draftForm.notes" type="textarea" placeholder="可填写资料说明" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="draftVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="saveDraft">保存</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="previewVisible" title="原件预览" width="820px">
      <iframe v-if="previewUrl" :src="previewUrl" width="100%" height="520px" frameborder="0" />
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import PageHeader from '../components/PageHeader.vue'
import FilterBar from '../components/FilterBar.vue'
import IntakeExtraction from '../components/IntakeExtraction.vue'
import intakeApi from '../api/intake'
import { handleError } from '../api/index'
import { useEnumsStore } from '../stores/enums'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { TAX_RATE_OPTIONS } from '../constants/taxRates'

const enumsStore = useEnumsStore()
enumsStore.fetchEnums()

const list = ref([])
const loading = ref(false)
const uploadingCount = ref(0)
const uploading = computed(() => uploadingCount.value > 0)
const uploadResults = ref([])
const saving = ref(false)
const total = ref(0)
const page = ref(1)
const pageSize = ref(20)
const filters = reactive({ status: '', keyword: '' })

const draftVisible = ref(false)
const draftRowId = ref(null)
const draftForm = reactive({})
const draftExtraction = ref(null)
const draftHasFile = ref(false)
const extracting = ref(false)

const previewVisible = ref(false)
const previewUrl = ref('')

const MISSING_LABELS = {
  invoice_no: '票号',
  direction: '方向',
  invoice_type: '类型',
  counterparty_name: '对方',
  issue_date: '开票日期',
  tax_rate: '税率',
  amount_with_tax: '价税合计',
  tax_amount: '税额',
}

const STATUS_TEXT = { pending: '待补全', linked: '已关联', posted: '已入账' }
const STATUS_TYPE = { pending: 'warning', linked: 'info', posted: 'success' }

function statusText(value) { return STATUS_TEXT[value] || value || '—' }
function extractionText(result) {
  return result ? ({ extracted: '候选待核对', partial: '部分候选待核对', manual: '需手动填写' }[result.status] || '需核对') : '尚未提取'
}
function statusType(value) { return STATUS_TYPE[value] || 'info' }
function fieldText(field) { return MISSING_LABELS[field] || field }
function moneyText(value) { return value === null || value === undefined ? '—' : Number(value).toFixed(2) }
function dateText(value) { return value ? String(value).slice(0, 10) : '—' }
function directionText(value) {
  const option = enumsStore.invoiceDirectionOptions.find(item => item.value === value)
  return option ? option.label : (value === 'in' ? '进项' : value === 'out' ? '销项' : '—')
}

async function loadIntakes() {
  loading.value = true
  try {
    const data = await intakeApi.listIntakes({
      status: filters.status || undefined,
      keyword: filters.keyword || undefined,
      skip: (page.value - 1) * pageSize.value,
      limit: pageSize.value,
    })
    list.value = data.items || []
    total.value = data.total || 0
  } catch (error) {
    handleError(error, { defaultMsg: '加载资料收件失败' })
  } finally {
    loading.value = false
  }
}

useAccountAwareData(() => {
  draftVisible.value = false
  draftRowId.value = null
  draftExtraction.value = null
  previewVisible.value = false
  if (previewUrl.value) URL.revokeObjectURL(previewUrl.value)
  previewUrl.value = ''
  uploadResults.value = []
  list.value = []
  loadIntakes()
})

function search() {
  page.value = 1
  loadIntakes()
}

function resetFilters() {
  filters.status = ''
  filters.keyword = ''
  search()
}

function beforeUpload(file) {
  const supported = /\.(pdf|png|jpe?g|webp)$/i.test(file.name)
  if (!supported) {
    uploadResults.value.push({ uid: file.uid, name: file.name, message: '未上传：支持PDF或图片原件' })
    ElMessage.warning('支持PDF及PNG、JPG、WEBP图片原件')
  }
  return supported
}

async function uploadFile(request) {
  uploadingCount.value += 1
  const item = reactive({ uid: request.file.uid, name: request.file.name, message: '正在处理' })
  uploadResults.value.push(item)
  try {
    const data = new FormData()
    data.append('file', request.file)
    const result = await intakeApi.uploadIntake(data)
    item.message = (result.duplicate ? '已有资料，' : '已保存原件，') + extractionText(result.extraction)
    if (result.duplicate) {
      ElMessage.warning('该文件已登记过，已显示原有收件')
    } else {
      ElMessage.success('资料已登记，请补全票面信息后再入账')
    }
    page.value = 1
    await loadIntakes()
    request.onSuccess?.(result)
  } catch (error) {
    item.message = '上传失败，其他资料继续处理；可单独重试此文件'
    handleError(error, { defaultMsg: '上传原件失败' })
    request.onError?.(error)
  } finally {
    uploadingCount.value -= 1
  }
}

function openDraft(row) {
  draftRowId.value = row.id
  draftExtraction.value = row.extraction
  draftHasFile.value = Boolean(row.file_path)
  Object.assign(draftForm, {
    invoice_no: row.invoice_no || '',
    direction: row.direction || '',
    invoice_type: row.invoice_type || '',
    counterparty_name: row.counterparty_name || '',
    seller_name: row.seller_name || '',
    buyer_name: row.buyer_name || '',
    issue_date: row.issue_date ? String(row.issue_date).slice(0, 10) : '',
    tax_rate: row.tax_rate === null || row.tax_rate === undefined ? '' : Number(row.tax_rate),
    amount_with_tax: row.amount_with_tax === null || row.amount_with_tax === undefined ? '' : Number(row.amount_with_tax),
    tax_amount: row.tax_amount === null || row.tax_amount === undefined ? '' : Number(row.tax_amount),
    notes: row.notes || '',
  })
  draftVisible.value = true
}

function applyCandidates(fields) {
  for (const [field, candidate] of Object.entries(fields)) {
    if (Object.hasOwn(draftForm, field) && (draftForm[field] === '' || draftForm[field] == null)) {
      draftForm[field] = field === 'tax_rate' ? Number(candidate.value) : candidate.value
    }
  }
  ElMessage.info('已填入空白字段，请核对、补齐方向和对方等信息后保存')
}

async function reextract() {
  extracting.value = true
  try {
    const result = await intakeApi.extractIntake(draftRowId.value)
    draftExtraction.value = result.extraction
    ElMessage.info('候选已更新，表单中已填写的内容保持不变')
    await loadIntakes()
  } catch (error) {
    handleError(error, { defaultMsg: '重新提取失败，仍可手动填写' })
  } finally { extracting.value = false }
}

function optionalNumber(value) {
  return value === '' || value === null || value === undefined ? null : value
}

async function saveDraft() {
  saving.value = true
  try {
    const result = await intakeApi.updateIntake(draftRowId.value, {
      invoice_no: draftForm.invoice_no || null,
      direction: draftForm.direction || null,
      invoice_type: draftForm.invoice_type || null,
      counterparty_name: draftForm.counterparty_name || null,
      seller_name: draftForm.seller_name || null,
      buyer_name: draftForm.buyer_name || null,
      issue_date: draftForm.issue_date || null,
      tax_rate: optionalNumber(draftForm.tax_rate),
      amount_with_tax: optionalNumber(draftForm.amount_with_tax),
      tax_amount: optionalNumber(draftForm.tax_amount),
      notes: draftForm.notes || '',
    })
    draftVisible.value = false
    if (result.status === 'linked') {
      ElMessage.info(`票号已存在，已关联到发票 #${result.invoice_id}`)
    } else if (result.missing_fields.length) {
      ElMessage.success('已保存，仍有缺失项：' + result.missing_fields.map(fieldText).join('、'))
    } else {
      ElMessage.success('票面信息已齐备，可以确认入账')
    }
    await loadIntakes()
  } catch (error) {
    handleError(error, { defaultMsg: '保存票面信息失败' })
  } finally {
    saving.value = false
  }
}

async function postRow(row) {
  try {
    await ElMessageBox.confirm(
      `确认将票号 ${row.invoice_no}、价税合计 ${moneyText(row.amount_with_tax)} 的资料正式入账？`,
      '确认入账',
      { confirmButtonText: '确认入账', cancelButtonText: '再核对一下', type: 'warning' },
    )
  } catch (cancelled) {
    return
  }
  try {
    const result = await intakeApi.postIntake(row.id)
    ElMessage.success(result.invoice_id ? `已入账，发票 #${result.invoice_id}` : '已入账')
    await loadIntakes()
  } catch (error) {
    handleError(error, { defaultMsg: '正式入账失败' })
  }
}

async function previewFile(row) {
  try {
    const blob = await intakeApi.fetchIntakeFile(row.id)
    if (previewUrl.value) URL.revokeObjectURL(previewUrl.value)
    previewUrl.value = URL.createObjectURL(blob)
    previewVisible.value = true
  } catch (error) {
    handleError(error, { defaultMsg: '读取原件失败' })
  }
}
</script>

<style scoped>
.intake-container { display: flex; flex-direction: column; gap: 16px; }
.missing { color: var(--el-color-warning); }
.complete { color: var(--el-color-success); }
.pagination-bar { display: flex; justify-content: flex-end; margin-top: 16px; }
.upload-results { margin-bottom: 16px; line-height: 1.6; color: var(--el-text-color-primary); }
.upload-results summary { cursor: pointer; }
.reextract { margin-bottom: 16px; }
</style>
