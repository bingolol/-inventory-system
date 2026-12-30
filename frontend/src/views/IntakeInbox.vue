<template>
  <div class="intake-container">
    <el-card shadow="never">
      <template #header>
        <PageHeader title="资料收件箱" description="找缺信息的资料选「待补全」。先核对原件，再打开对应行的业务确认。" >
          <template #actions>
            <el-upload
              ref="uploadRef"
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

      <FilterBar hint="可用票号、交易对方或文件名查找。仅上传资料不会入账。" @search="search" @reset="resetFilters">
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
        <ul>
          <li v-for="item in uploadResults" :key="item.uid">
            <strong>{{ item.name }}</strong><span>{{ item.message }}</span>
          </li>
        </ul>
      </details>
      <el-table data-testid="intake-table" :data="list" v-loading="loading">
        <template #empty>
          <ReadFeedback :status="listResource.status.value" empty
            :data-testid="listResource.status.value === RESOURCE_ERROR ? 'intake-list-error' : undefined"
            error-text="收件列表读取失败，不能当作没有收件资料"
            empty-text="还没有收件资料，可多选上传PDF或图片原件" @retry="loadIntakes" />
        </template>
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
            <span :class="['status-badge', statusType(row.status)]">{{ statusText(row.status) }}</span>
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
        <el-table-column label="操作" width="320" fixed="right">
          <template #default="{ row }">
            <el-button link :disabled="!row.file_path" @click="previewFile(row)">原件</el-button>
            <el-button link :disabled="row.status !== 'pending'" @click="openDraft(row)">补全</el-button>
            <el-button
              link
              type="primary"
              data-testid="intake-note-btn"
              :disabled="row.status === 'posted'"
              @click="openNote(row)"
            >更正备注</el-button>
            <el-button link type="danger" :disabled="row.status !== 'pending'" @click="removeIntake(row)">删除</el-button>
            <el-button link type="primary" @click="businessRow = row">业务确认</el-button>
          </template>
        </el-table-column>
      </el-table>

      <div class="pagination-bar">
        <el-pagination
          v-model:current-page="pagination.page.value"
          v-model:page-size="pagination.pageSize.value"
          :total="pagination.total.value"
          :page-sizes="[10, 20, 50, 100]"
          layout="total, sizes, prev, pager, next"
          @current-change="pagination.onCurrentChange"
          @size-change="pagination.onSizeChange"
        />
      </div>
    </el-card>

    <el-dialog v-model="draftVisible" title="补全票面信息" width="min(900px, calc(100vw - 32px))">
      <FlowGuidance data-testid="intake-draft-next" title="只补票面信息，不确认业务" check>
        看原件再核对号码、日期、金额；候选只填空白。保存这里只更新草稿，是否入账要在业务确认中另行决定。
      </FlowGuidance>
      <IntakeExtraction v-if="draftExtraction" :result="draftExtraction" @apply="applyCandidates" />
      <el-button v-if="draftHasFile" :loading="extracting" class="reextract" @click="reextract">重新提取候选</el-button>
      <el-form :model="draftForm" label-width="100px" class="intake-face-form">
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
        <el-form-item label="备注" class="intake-face-wide">
          <el-input v-model="draftForm.notes" type="textarea" placeholder="可填写资料说明" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="draftVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="saveDraft">保存</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="noteVisible" title="更正备注" width="min(560px, calc(100vw - 32px))" data-testid="intake-note-dialog">
      <FlowGuidance data-testid="intake-note-next" title="核对旧备注，再写新备注和原因">
        这里不改原件和金额，也不做入账。需要补票面内容，请用「补全」。
      </FlowGuidance>
      <el-form :model="noteForm" label-width="100px">
        <el-form-item label="当前备注">
          <span data-testid="intake-note-current">{{ noteRow?.notes || '（无）' }}</span>
        </el-form-item>
        <el-form-item label="更正后备注" required>
          <el-input
            v-model="noteForm.notes"
            data-testid="intake-note-input"
            type="textarea"
            :rows="3"
            placeholder="可清空；保存后以此内容为准"
          />
        </el-form-item>
        <el-form-item label="更正原因" required>
          <el-input
            v-model="noteForm.reason"
            data-testid="intake-note-reason"
            type="textarea"
            :rows="3"
            placeholder="说明为什么更正，例如：关联后旧提示已不适用"
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="noteVisible = false">取消</el-button>
        <el-button type="primary" :loading="savingNote" data-testid="intake-note-submit" @click="submitNote">保存更正</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="previewVisible" title="原件预览" width="820px" @close="clearPreview">
      <p v-if="previewTarget" class="page-action-hint intake-original-name">{{ previewTarget.original_filename }}</p>
      <FlowGuidance title="看本次上传的原件">
        在这里核对内容不会保存票面、确认业务或入账。
      </FlowGuidance>
      <iframe v-if="previewUrl && previewBlob.mimeType.value === 'application/pdf'" :src="previewUrl" title="上传的原件" class="intake-preview-frame" />
      <el-image v-else-if="previewUrl" :src="previewUrl" fit="contain" style="max-width:100%;max-height:60vh;" alt="授权的收件原始图片" />
      <ReadFeedback v-else-if="previewTarget" :status="previewResource.status.value"
        error-text="原件没有读到。可以重试，不影响票面或入账状态。" empty-text="无法显示原件。"
        @retry="loadPreview" />
    </el-dialog>
    <el-drawer :model-value="Boolean(businessRow)" title="确认业务与入账" size="min(920px, 96vw)" @close="businessRow = null">
      <IntakeBusiness v-if="businessRow" :key="businessRow.id" :intake="businessRow" @changed="loadIntakes" />
    </el-drawer>
  </div>
</template>

<script setup>
import FlowGuidance from '../components/FlowGuidance.vue'
import { computed, nextTick, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { useRoute, useRouter } from 'vue-router'
import PageHeader from '../components/PageHeader.vue'
import FilterBar from '../components/FilterBar.vue'
import ReadFeedback from '../components/ReadFeedback.vue'
import { RESOURCE_ERROR } from '../composables/readResource'
import IntakeExtraction from '../components/IntakeExtraction.vue'
import IntakeBusiness from '../components/IntakeBusiness.vue'
import intakeApi from '../api/intake'
import { handleError } from '../api/index'
import { formatDate, formatMoney } from '../utils/format'
import { useEnumsStore } from '../stores/enums'
import { useAccountStore } from '../stores/account'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { usePagination } from '../composables/usePagination'
import { httpReadResource } from '../composables/readAdapters'
import { decodePage, DecodeError, RESOURCE_SUCCESS } from '../composables/readResource'
import { useAttachmentScope, useLedgerBoundBlob, SAFE_FILE_PREVIEW_TYPES } from '../composables/useLedgerBoundBlob'
import {createLedgerScope} from '../utils/ledgerScope'
import { TAX_RATE_OPTIONS } from '../constants/taxRates'

const enumsStore=useEnumsStore()
const authority=createLedgerScope()
let draftScope=null,noteScope=null
const uploadBindings=new WeakMap()
const authorized=scope=>scope?.verified&&scope.writable&&authority.same(scope)
enumsStore.fetchEnums()

const uploadingCount = ref(0)
const uploading = computed(() => uploadingCount.value > 0)
const uploadResults = ref([])
const saving = ref(false)
const filters = reactive({ status: '', keyword: '' })

const draftVisible = ref(false)
const draftRowId = ref(null)
const draftForm = reactive({})
const draftExtraction = ref(null)
const draftHasFile = ref(false)
const extracting = ref(false)

const previewScope=useAttachmentScope()
const previewBlob=useLedgerBoundBlob(previewScope)
const previewResource={status:previewBlob.status}
const previewVisible=ref(false)
const previewUrl=previewBlob.url
const previewTarget=ref(null)
let previewBinding=null
const businessRow = ref(null)
const noteVisible = ref(false)
const noteRow = ref(null)
const noteForm = reactive({ notes: '', reason: '' })
const savingNote = ref(false)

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
function moneyText(value) { return value === null || value === undefined || value === '' ? '—' : formatMoney(value) }
function dateText(value) { return value ? formatDate(value) : '—' }
function directionText(value) {
  const option = enumsStore.invoiceDirectionOptions.find(item => item.value === value)
  return option ? option.label : (value === 'in' ? '进项' : value === 'out' ? '销项' : '—')
}

// 收件列表：读取走取数资源，失败与空严格分开。
// 资源自己按「账本 + 筛选 + 分页」作废旧一代请求，页面不再手写竞态序号。
const listParams = () => ({
  status: filters.status || undefined,
  keyword: filters.keyword || undefined,
  page: pagination.page.value,
  page_size: pagination.pageSize.value,
})
const listResource = httpReadResource({
  request: scope => intakeApi.listIntakes(listParams(),scope),
  decode: (raw) => decodePage(raw, { label: '收件列表' }),
  isEmpty: (pageData) => pageData.items.length === 0,
  key: () => `${accountStore.currentAccountId}|${JSON.stringify(listParams())}`,
  label: '收件列表',
})
const list = computed(() => (listResource.status.value === 'success' ? listResource.data.value.items : []))
const loading = computed(() => listResource.status.value === 'loading')

async function loadIntakes() {
  const current=await listResource.reload()
  if(!current&&listResource.status.value!=='error')return false
  if (listResource.status.value === 'error') {
    handleError(listResource.error.value, { defaultMsg: '加载资料收件失败' })
    pagination.setTotal(0)
    return
  }
  if(listResource.status.value!=='success')return false
  pagination.setTotal(listResource.data.value.total)
  return true
}

// 分页状态统一走 usePagination：翻页/改页大小后自动重新加载，onSizeChange 会先重置页码
const pagination = usePagination({ defaultPageSize: 20, onPageChange: loadIntakes })

// 续办：离开页面时把状态与页码写进 sessionStorage，只有同一作用域恢复；不保存搜索关键词。
// sessionStorage 是标签页内的会话级存储：不跨标签页共享、关闭标签页即丢，符合「接着上次办」而不是
// 「永久记住我的筛选」的语义。跨账本丢弃（只认写入时的账本）；恢复的是筛选与页码，
// 与 ?intake= 直达参数的消费（openFromQuery 抹参）互不干扰。
const RESTORE_KEY = 'intake-list-state-v2'
const accountStore = useAccountStore()

onBeforeUnmount(() => {
  sessionStorage.setItem(RESTORE_KEY, JSON.stringify({
    scope:authority.key(),
    status: filters.status,
    page: pagination.page.value,
    pageSize: pagination.pageSize.value,
  }))
})

function restoreListState() {
  let saved = null
  try { saved = JSON.parse(sessionStorage.getItem(RESTORE_KEY) || 'null') } catch { saved = null }
  if (!saved || saved.scope!==authority.key()) return
  filters.status = saved.status || ''
  filters.keyword=''
  pagination.page.value = saved.page || 1
  pagination.pageSize.value = saved.pageSize || 20
}

watch(authority.key,()=>{draftScope=null;noteScope=null;businessRow.value=null;draftVisible.value=false;noteVisible.value=false;draftExtraction.value=null;uploadResults.value=[];filters.keyword='';filters.status='';pagination.page.value=1;pagination.setTotal(0)},{flush:'sync'})
useAccountAwareData(() => {
  businessRow.value = null
  draftVisible.value = false
  draftRowId.value = null
  draftExtraction.value = null
  noteVisible.value = false
  noteRow.value = null
  noteForm.notes = ''
  noteForm.reason = ''
  previewVisible.value = false
  clearPreview()
  uploadResults.value = []
  restoreListState()
  loadIntakes()
})

// 待办直达：/intake?intake=<id> 自动打开该资料的业务确认抽屉。
// 只消费一次——命中或未命中都把参数从地址栏抹掉，避免用户点「返回列表」又被参数拉回；
// 未命中（已处理/已删除/不在当前筛选）时明确警告，不静默停在列表。
const route = useRoute()
const router = useRouter()

async function openFromQuery() {
  const id=Number(route.query.intake)
  if(!id||listResource.status.value!==RESOURCE_SUCCESS)return
  const row = list.value.find(item => item.id === id)
  if (!row) {
    ElMessage.warning('该资料不在当前列表，可能已处理或已删除；请按状态筛选后核对。')
    router.replace({ query: { ...route.query, intake: undefined } })
    return
  }
  businessRow.value = row
  router.replace({ query: { ...route.query, intake: undefined } })
}

// 触发时机：列表每次加载完都尝试（首次进入时参数已在、列表还没回来）；
// 已在收件箱页时参数变化（组件不重挂载、列表不重载）也要能触发。
watch([list, () => route.query.intake], () => { openFromQuery() })

// 上传快捷入口：工作台「上传资料」指向 /intake?upload=1，进入页面后直接唤起文件选择。
// 唤起路线（实测二选一，不并存）：el-upload 的模板 ref 是组件实例，其根 div 内是
// upload-content 渲染的原生 input[type=file]，程序化点这个 input 即官方唤起机制
// （el-upload 内部 handleClick 就是 inputRef.click()）；不能 ref 行内 el-button 再
// .click()——按钮组件实例上没有 click 方法，调用会抛错。
const uploadRef = ref(null)
watch(() => route.query.upload, (value) => {
  if (value !== '1') return
  // immediate 首次触发发生在挂载前、模板 ref 尚未绑定，必须等挂载完成后再点，否则首次进入静默失效
  nextTick(() => {
    uploadRef.value?.$el?.querySelector('input[type=file]')?.click()
  })
}, { immediate: true })

function search() {
  pagination.resetPage()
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
  const scope=authority.capture()
  if(supported&&authorized(scope))uploadBindings.set(file,scope)
  return supported&&authorized(scope)
}

async function uploadFile(request) {
  const scope=uploadBindings.get(request.file)
  if(!authorized(scope))return
  uploadBindings.delete(request.file)
  uploadingCount.value += 1
  const item = reactive({ uid: request.file.uid, name: request.file.name, message: '正在处理' })
  uploadResults.value.push(item)
  try {
    const data = new FormData()
    data.append('file', request.file)
    const result = await intakeApi.uploadIntake(data,scope.api)
    if(!authorized(scope))return
    item.message = (result.duplicate ? '已有资料，' : '已保存原件，') + extractionText(result.extraction)
    pagination.resetPage()
    await loadIntakes()
    if(authorized(scope))request.onSuccess?.(result)
  } catch (error) {
    if(!authorized(scope))return
    item.message = '上传结果待核，请先查原件是否已保存，避免重复上传'
    handleError(error, { defaultMsg: '上传原件失败' })
    request.onError?.(error)
  } finally {
    uploadingCount.value -= 1
  }
}

function openDraft(row) {
  const scope=authority.capture()
  if(!authorized(scope))return
  draftScope=scope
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

function openNote(row) {
  const scope=authority.capture()
  if(!authorized(scope))return
  noteScope=scope
  noteRow.value = row
  noteForm.notes = row.notes || ''
  noteForm.reason = ''
  noteVisible.value = true
}

async function submitNote() {
  const scope=noteScope,id=noteRow.value?.id
  if(!authorized(scope)||savingNote.value||!id)return
  const reason = noteForm.reason.trim()
  if (!reason) {
    ElMessage.warning('请填写更正原因')
    return
  }
  savingNote.value = true
  try {
    await intakeApi.updateIntakeNotes(id,{notes:noteForm.notes,reason},scope.api)
    if(!authorized(scope))return
    ElMessage.info('备注更正请求已返回，请核对原件实际备注与审计记录')
    noteVisible.value = false
    await loadIntakes()
  } catch (error) {
    if(authorized(scope))handleError(error, { defaultMsg: '更正结果待核，请重新读取原件' })
  } finally {
    savingNote.value = false
  }
}

async function removeIntake(row) {
  const scope=authority.capture()
  if(!authorized(scope))return
  try {
    await ElMessageBox.confirm(
      [
        `资料：${row.original_filename || '未命名原件'}`,
        '移除此条待处理收件和草稿；原始文件保留，不删除已入账记录。',
        '只可删除未入账、未关联的资料。不确定就保留。',
      ].join('\n'),
      '删除未入账资料',
      { confirmButtonText: '删除资料', cancelButtonText: '保留资料', type: 'warning' },
    )
  } catch {
    return
  }
  try {
    if(!authorized(scope))return
    await intakeApi.deleteIntake(row.id,scope.api)
    if(!authorized(scope))return
    ElMessage.info('移除请求已返回，请重新核对资料列表。')
    await loadIntakes()
  } catch (error) {
    if(authorized(scope))handleError(error,{defaultMsg:'移除结果待核；关联或已入账资料不能移除'})
  }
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
  const scope=draftScope,id=draftRowId.value
  if(!authorized(scope)||!id||extracting.value)return
  extracting.value = true
  try {
    const result = await intakeApi.extractIntake(id,scope.api)
    if(!authorized(scope)||id!==draftRowId.value)return
    draftExtraction.value = result.extraction
    ElMessage.info('候选已更新，表单中已填写的内容保持不变')
    await loadIntakes()
  } catch (error) {
    if(authorized(scope))handleError(error, { defaultMsg: '重新提取失败，仍可手动填写' })
  } finally { extracting.value = false }
}

function optionalNumber(value) {
  return value === '' || value === null || value === undefined ? null : value
}

async function saveDraft() {
  const scope=draftScope,id=draftRowId.value
  if(!authorized(scope)||!id||saving.value)return
  saving.value = true
  try {
    const result = await intakeApi.updateIntake(id, {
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
    },scope.api)
    if(!authorized(scope)||id!==draftRowId.value)return
    draftVisible.value = false
    if (result.status === 'linked') {
      ElMessage.info(`票号已存在，已关联到发票 #${result.invoice_id}`)
    } else if (result.missing_fields.length) {
      ElMessage.success('已保存，仍有缺失项：' + result.missing_fields.map(fieldText).join('、'))
    } else {
      ElMessage.success('票面信息已齐备，请继续确认业务事实并预演')
    }
    await loadIntakes()
  } catch (error) {
    if(authorized(scope))handleError(error,{defaultMsg:'保存票面结果待核，请重读原件'})
  } finally {
    saving.value = false
  }
}

function clearPreview() {
  previewBlob.clear()
  previewBinding=null
  previewTarget.value=null
}
onBeforeUnmount(clearPreview)
watch(previewScope.key,()=>{previewVisible.value=false;clearPreview()},{flush:'sync'})

async function loadPreview(){
  const id=previewTarget.value?.id,current=previewBinding
  if(!previewVisible.value || !previewScope.same(current) || !Number.isSafeInteger(id) || id<=0)return
  return previewBlob.load(scope=>intakeApi.fetchIntakeFile(id,scope),SAFE_FILE_PREVIEW_TYPES,current)
}
function previewFile(row){
  const current=previewScope.capture()
  if(!current || !Number.isSafeInteger(row.id) || row.id<=0)return
  clearPreview()
  previewBinding=current
  previewTarget.value=row
  previewVisible.value=true
  return loadPreview()
}
watch(previewVisible,visible=>{if(!visible)clearPreview()},{flush:'sync'})
</script>

<style scoped>
@media (min-width: 1024px) and (hover: hover) and (pointer: fine) {
  .intake-face-form {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    column-gap: var(--spacing-4);
    align-items: start;
  }
  .intake-face-wide { grid-column: 1 / -1; }
  .intake-face-form :deep(.el-form-item__content) { min-width: 0; }
}
.intake-original-name { overflow-wrap: anywhere; }
.intake-preview-frame { width: 100%; height: min(520px, 62vh); border: 0; display: block; }
.intake-container { display: flex; flex-direction: column; gap: 16px; }
.missing { color: var(--el-color-warning); }
.complete { color: var(--el-color-success); }
.pagination-bar { display: flex; justify-content: flex-end; margin-top: 16px; }
.upload-results { margin-bottom: 16px; line-height: 1.6; color: var(--el-text-color-primary); }
.upload-results summary { cursor: pointer; }
.reextract { margin-bottom: 16px; }
.upload-results li { padding-block: 4px; overflow-wrap: anywhere; }
.upload-results li strong { display: inline-block; margin-inline-end: var(--spacing-2); color: var(--text-primary); }
.upload-results li span { color: var(--text-secondary); }
</style>
