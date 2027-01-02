<template>
  <div>
    <FlowGuidance title="先核对当前个人账本，再记或查">
      日常私人收支记在这里；替公司垫付款请回对应公司账本，不混作个人支出。
    </FlowGuidance>
    <div class="personal-totals">
      <StatCards :items="statItems" />
    </div>

    <el-row :gutter="16" class="personal-charts">
      <el-col :xs="24" :span="12">
        <el-card shadow="never">
          <template #header>
            <div class="personal-section-title">
              <span style="font-weight:600;">分类统计</span>
              <el-radio-group v-model="categoryChartType" size="small" @change="loadCategorySummary">
                <el-radio-button value="expense">支出</el-radio-button>
                <el-radio-button value="income">收入</el-radio-button>
              </el-radio-group>
            </div>
          </template>
          <v-chart :option="categoryChartOption" autoresize style="height: 300px;" />
        </el-card>
      </el-col>
      <el-col :xs="24" :span="12">
        <el-card shadow="never">
          <template #header>
            <div class="personal-section-title">
              <span style="font-weight:600;">月度趋势</span>
              <el-radio-group v-model="monthlyChartType" size="small" @change="loadMonthlySummary">
                <el-radio-button value="all">全部</el-radio-button>
                <el-radio-button value="expense">支出</el-radio-button>
                <el-radio-button value="income">收入</el-radio-button>
              </el-radio-group>
            </div>
          </template>
          <v-chart :option="monthlyChartOption" autoresize style="height: 300px;" />
        </el-card>
      </el-col>
    </el-row>

    <el-card shadow="never">
      <template #header>
        <div class="personal-section-title">
          <span style="font-weight:600;">流水记录</span>
          <el-button type="primary" size="small" @click="openCreate"><el-icon><Plus /></el-icon> 记一笔</el-button>
        </div>
      </template>
      <div class="personal-filters">
        <el-select v-model="typeFilter" placeholder="类型筛选" clearable style="width:120px" @change="onTypeChange">
          <el-option label="收入" value="income" />
          <el-option label="支出" value="expense" />
        </el-select>
        <el-select v-model="categoryFilter" placeholder="分类筛选" clearable style="width:130px" @change="loadData">
          <el-option v-for="cat in filterCategoryOptions" :key="cat" :label="cat" :value="cat" />
        </el-select>
        <el-date-picker v-model="dateRange" class="personal-range" type="daterange" range-separator="至" start-placeholder="开始日期" end-placeholder="结束日期" value-format="YYYY-MM-DD" @change="loadData" />
        <el-button @click="loadData">查询</el-button>
      </div>
      <el-table :data="list" stripe style="width:100%">
        <template #empty>
          <!-- 读取失败不得显示「暂无流水」：失败与确实没有数据是两件事 -->
          <el-empty v-if="listResource.status.value === 'error'" data-testid="personal-list-error"
                    description="个人流水读取失败，不能当作没有流水记录">
            <el-button size="small" @click="loadData">重新加载</el-button>
          </el-empty>
          <el-empty v-else-if="listResource.status.value === 'loading'" description="取数中…" />
          <el-empty v-else description="暂无个人流水记录" />
        </template>
        <el-table-column prop="date" label="日期" min-width="120">
          <template #default="{ row }">{{ formatDate(row.date) }}</template>
        </el-table-column>
        <el-table-column prop="type" label="类型" min-width="90">
          <template #default="{ row }">
            <span class="status-badge" :class="row.type === 'income' ? 'success' : 'danger'">
              {{ row.type === 'income' ? '收入' : '支出' }}
            </span>
          </template>
        </el-table-column>
        <el-table-column prop="category" label="分类" min-width="120" />
        <el-table-column prop="amount" label="金额" min-width="120">
          <template #default="{ row }">
            <span :style="{ color: row.type === 'income' ? 'var(--success)' : 'var(--danger)', fontWeight: 600 }">
              {{ row.type === 'income' ? '+' : '-' }}¥{{ formatMoney(row.amount) }}
            </span>
          </template>
        </el-table-column>
        <el-table-column prop="description" label="备注" min-width="150" />
        <el-table-column prop="image_url" label="附件" min-width="70" align="center">
          <template #default="{ row }">
            <RecordAttachmentButton business-type="personal" :record-id="row.id" />
          </template>
        </el-table-column>
        <el-table-column label="操作" width="120" fixed="right">
          <template #default="{ row }">
            <el-button size="small" link type="primary" @click="openEdit(row)">编辑</el-button>
            <el-popconfirm :title="recordDeletion(row)" :width="308" popper-class="decision-review-popper"
              confirm-button-text="删除流水" cancel-button-text="保留流水" @confirm="handleDelete(row.id)">
              <template #reference><el-button size="small" link type="danger">删除</el-button></template>
            </el-popconfirm>
          </template>
        </el-table-column>
      </el-table>
      <div class="personal-summary">
        <div class="personal-summary-totals">
          <span>筛选合计：</span>
          <span class="c-success" style="font-weight:600;">收入 ¥{{ formatMoney(filterSummary.sum_income) }}</span>
          <span class="c-danger" style="font-weight:600;">支出 ¥{{ formatMoney(filterSummary.sum_expense) }}</span>
          <span class="c-primary" style="font-weight:600;">结余 ¥{{ formatMoney(filterSummary.sum_balance) }}</span>
        </div>
        <el-pagination v-model:current-page="pagination.page.value" v-model:page-size="pagination.pageSize.value" :total="pagination.total.value" :page-sizes="[10,20,50,100]" layout="total, sizes, prev, pager, next" @current-change="pagination.onCurrentChange" @size-change="pagination.onSizeChange" />
      </div>
    </el-card>

    <el-dialog v-model="dialogVisible" :title="editingId ? '编辑记录' : '记一笔'" width="min(460px, calc(100vw - 28px))" destroy-on-close>
      <FlowGuidance data-testid="personal-entry-next" :title="editingId ? '更正当前记录' : '确认这是本个人账本的一笔收支'" check>
        看清类型、日期和金额再保存。要回看已记的记录，请取消并使用流水列表。
      </FlowGuidance>
      <el-form :model="form" :rules="rules" ref="formRef" label-width="0" style="padding-right:20px;">
        <FormField label="类型" label-width="80px" prop="type">
          <el-radio-group v-model="form.type">
            <el-radio-button value="income">收入</el-radio-button>
            <el-radio-button value="expense">支出</el-radio-button>
          </el-radio-group>
        </FormField>
        <FormField label="金额" label-width="80px" prop="amount">
          <el-input-number v-model="form.amount" :min="0.01" :precision="2" style="width:100%" />
        </FormField>
        <FormField label="分类" label-width="80px" prop="category">
          <el-select v-model="form.category" placeholder="请选择分类" clearable>
            <el-option v-for="cat in categoryOptions" :key="cat" :label="cat" :value="cat" />
          </el-select>
        </FormField>
        <FormField label="日期" label-width="80px" prop="date">
          <el-date-picker v-model="form.date" type="date" value-format="YYYY-MM-DD" style="width:100%" />
        </FormField>
        <FormField label="备注" label-width="80px">
          <el-input v-model="form.description" type="textarea" :rows="2" />
        </FormField>
        <FormField label="附件图片" label-width="80px">
          <ImageUpload v-if="editingId" business-type="personal" :record-id="editingId" :active="dialogVisible" />
          <DraftAttachmentPicker v-else business-type="personal" :active="dialogVisible" v-model="personalDraftAttachment" @busy="personalDraftBusy=$event" />
        </FormField>
      </el-form>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="submitting" :disabled="personalDraftBusy" @click="save">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import FlowGuidance from '../components/FlowGuidance.vue'
import { ref, computed } from 'vue'
import { ElMessage } from 'element-plus'
import VChart from 'vue-echarts'
import { use } from 'echarts/core'
import { BarChart } from 'echarts/charts'
import { GridComponent, TooltipComponent, LegendComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import personalApi from '../api/personal'
import { formatMoney, formatDate } from '../utils/format'
import { handleError } from '../api/index'
import RecordAttachmentButton from '../components/RecordAttachmentButton.vue'
import DraftAttachmentPicker from '../components/DraftAttachmentPicker.vue'
import {useAttachmentScope} from '../composables/useLedgerBoundBlob'
import {bindDraftAfterSave} from '../utils/draftAttachment'
import ImageUpload from '../components/ImageUpload.vue'
import FormField from '../components/FormField.vue'
import StatCards from '../components/StatCards.vue'
import { useEnumsStore } from '../stores/enums'
import { useAccountStore } from '../stores/account'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { usePagination } from '../composables/usePagination'
import { httpReadResource } from '../composables/readAdapters'
import { decodePage } from '../composables/readResource'
import { useCrudDialog } from '../composables/useCrudDialog'
import { today } from '../utils/date'

use([BarChart, GridComponent, TooltipComponent, LegendComponent, CanvasRenderer])


function recordDeletion(row) {
  return [
    `流水日期：${formatDate(row.date)}`,
    `${row.type === 'income' ? '收入' : '支出'}：¥${formatMoney(row.amount)}`,
    '只删除当前个人账本里的这一笔记录。',
  ].join('\n')
}
const enumsStore = useEnumsStore()
const accountStore = useAccountStore()

const summary = ref({})
const typeFilter = ref('')
const categoryFilter = ref('')
const dateRange = ref(null)

// 个人流水列表：读取走取数资源，失败与空严格分开。
// 合计（sum_income/sum_expense/sum_balance）由后端按筛选集聚合，前端不自行求和。
const listParams = () => {
  const params = { page: pagination.page.value, page_size: pagination.pageSize.value }
  if (typeFilter.value) params.type = typeFilter.value
  if (categoryFilter.value) params.category = categoryFilter.value
  if (dateRange.value) { params.start_date = dateRange.value[0]; params.end_date = dateRange.value[1] }
  return params
}
const listResource = httpReadResource({
  request: () => personalApi.getPersonalTransactions(listParams()),
  decode: (raw) => decodePage(raw, { label: '个人流水' }),
  isEmpty: (pageData) => pageData.items.length === 0,
  key: () => `${accountStore.currentAccountId}|${JSON.stringify(listParams())}`,
  label: '个人流水',
})
const list = computed(() => (listResource.status.value === 'success' ? listResource.data.value.items : []))
const filterSummary = computed(() => {
  const raw = listResource.status.value === 'success' ? listResource.data.value.raw : null
  if (!raw) return { sum_income: null, sum_expense: null, sum_balance: null }
  return {
    sum_income: raw.sum_income ?? null,
    sum_expense: raw.sum_expense ?? null,
    sum_balance: raw.sum_balance ?? null,
  }
})

// 分页（onSizeChange 已内置重置页码为 1）
const pagination = usePagination({ defaultPageSize: 20, onPageChange: () => loadData() })

// 图表相关
const categoryChartType = ref('expense')
const categorySummaryData = ref([])
const monthlyChartType = ref('all')
const monthlySummaryData = ref([])

const statItems = computed(() => [
  { label: '本月收入', value: `¥${formatMoney(summary.value.month_income)}`, color: 'success' },
  { label: '本月支出', value: `¥${formatMoney(summary.value.month_expense)}`, color: 'danger' },
  { label: '本月结余', value: `¥${formatMoney(summary.value.month_balance)}`, color: 'primary' }
])

const categoryChartOption = computed(() => {
  const data = categorySummaryData.value
  return {
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    grid: { left: 50, right: 20, top: 20, bottom: 20 },
    xAxis: { type: 'value', axisLabel: { formatter: val => val >= 10000 ? (val / 10000).toFixed(1) + '万' : val } },
    yAxis: { type: 'category', data: data.map(d => d.category), inverse: true },
    series: [{
      type: 'bar',
      data: data.map(d => d.total),
      itemStyle: { color: categoryChartType.value === 'income' ? '#8ca06f' : '#ef4444', borderRadius: [0, 4, 4, 0] },
      label: { show: true, position: 'right', formatter: params => '¥' + formatMoney(params.value) }
    }]
  }
})

const monthlyChartOption = computed(() => {
  const data = monthlySummaryData.value
  return {
    tooltip: { trigger: 'axis' },
    grid: { left: 50, right: 20, top: 20, bottom: 30 },
    xAxis: { type: 'category', data: data.map(d => d.label) },
    yAxis: { type: 'value', axisLabel: { formatter: val => val >= 10000 ? (val / 10000).toFixed(1) + '万' : val } },
    series: [{
      type: 'bar',
      data: data.map(d => d.total),
      itemStyle: { color: monthlyChartType.value === 'income' ? '#8ca06f' : monthlyChartType.value === 'expense' ? '#ef4444' : '#9c87f5', borderRadius: [4, 4, 0, 0] },
      label: { show: true, position: 'top', formatter: params => '¥' + formatMoney(params.value) }
    }]
  }
})

// 分类选项（从 enumsStore 获取，根据收入/支出动态切换）
const expenseCategories = computed(() => enumsStore.getValues('personal_expense_categories'))
const incomeCategories = computed(() => enumsStore.getValues('personal_income_categories'))

// 类型筛选变更时清空分类筛选并重新加载
const onTypeChange = () => {
  categoryFilter.value = ''
  loadData()
}

const loadData = async () => {
  const current=await listResource.reload()
  if(!current&&listResource.status.value!=='error')return false
  if (listResource.status.value === 'error') {
    handleError(listResource.error.value, { defaultMsg: '加载个人流水失败，请检查网络连接' })
    pagination.total.value = 0
    return
  }
  // A scope change/unmount can invalidate the successful response before this
  // awaiting caller resumes. Do not read null or publish another scope's total.
  const page = listResource.status.value === 'success' ? listResource.data.value : null
  if (!page) return false
  pagination.total.value = page.total ?? 0
}

const loadSummary = async () => {
  try {
    summary.value = await personalApi.getPersonalSummary()
  } catch (e) { handleError(e, { feedback: 'silent' }) }
}

const loadCategorySummary = async () => {
  try {
    const params = { type: categoryChartType.value }
    if (dateRange.value) { params.start_date = dateRange.value[0]; params.end_date = dateRange.value[1] }
    categorySummaryData.value = await personalApi.getPersonalCategorySummary(params)
  } catch (e) { handleError(e, { feedback: 'silent' }) }
}

const loadMonthlySummary = async () => {
  try {
    const params = {}
    if (monthlyChartType.value !== 'all') params.type = monthlyChartType.value
    monthlySummaryData.value = await personalApi.getPersonalMonthlySummary(params)
  } catch (e) { handleError(e, { feedback: 'silent' }) }
}

const personalDraftAttachment=ref(null)
const personalDraftBusy=ref(false)
const attachmentScope=useAttachmentScope()
async function createPersonalWithAttachment(payload,scope){
  const attachment=personalDraftAttachment.value,current=attachmentScope.capture()
  const result=await personalApi.createPersonalTransaction(payload,scope)
  if(!attachmentScope.same(current))return result
  const amount=result?.amount
  const verified=Number.isSafeInteger(result?.id)&&result.id>0&&
    result.account_id===Number(current.api._boundAccountId)&&current.api._boundAccountId===scope?._boundAccountId&&
    result.type===payload.type&&result.category===payload.category&&
    ['string','number'].includes(typeof amount)&&String(amount).trim()!==''&&
    Number.isFinite(Number(amount))&&Number(amount)===Number(payload.amount)&&
    typeof result.date==='string'&&formatDate(result.date)===payload.date&&
    result.description===(payload.description??'')
  if(!verified){
    ElMessage.warning('个人流水回执待核，请核对原记录，私人图片保留待核，不要重复入账')
  }else if(attachment)await bindDraftAfterSave(attachment,'personal',result.id,attachmentScope,current)
  if(attachmentScope.same(current)&&personalDraftAttachment.value===attachment)personalDraftAttachment.value=null
  return result
}

const {
  dialogVisible,
  editingId,
  form,
  formRef,
  submitting,
  rules,
  openCreate,
  openEdit,
  save
} = useCrudDialog({
  api: { create: createPersonalWithAttachment, update: personalApi.updatePersonalTransaction },
  createEmptyForm: () => ({ type: 'expense', amount: 0, category: '', date: today(), description: '' }),
  rules: {
    type: [{ required: true, message: '请选择类型', trigger: 'change' }],
    amount: [
      { required: true, message: '请输入金额', trigger: 'blur' },
      { validator: (rule, value, callback) => { if (value === null || value === undefined || Number(value) <= 0) callback(new Error('金额必须大于0')); else callback() }, trigger: 'blur' }
    ],
    category: [{ required: true, message: '请选择分类', trigger: 'change' }],
    date: [{ required: true, message: '请选择日期', trigger: 'change' }]
  },
  mapEdit: (row) => ({
    type: row.type,
    amount: Number(row.amount) || 0,
    category: row.category || '',
    date: row.date ? formatDate(row.date) : '',
    description: row.description || '',
  }),
  createText: '记录成功',
  editText: '更新成功',
  onSuccess: () => { loadData(); loadSummary(); loadCategorySummary(); loadMonthlySummary() }
})

// 表单分类选项：根据收入/支出动态切换
const categoryOptions = computed(() => form.value.type === 'income' ? incomeCategories.value : expenseCategories.value)

// 筛选栏分类选项：根据类型筛选动态切换，未选类型时显示全部
const filterCategoryOptions = computed(() => {
  if (typeFilter.value === 'income') return incomeCategories.value
  if (typeFilter.value === 'expense') return expenseCategories.value
  return [...incomeCategories.value, ...expenseCategories.value]
})

const handleDelete = async (id) => {
  try {
    await personalApi.deletePersonalTransaction(id)
    ElMessage.success('已删除')
    loadData()
    loadSummary()
    loadCategorySummary()
    loadMonthlySummary()
  } catch (e) { handleError(e, { defaultMsg: '删除失败，请检查该记录是否可删除' }) }
}

useAccountAwareData(loadData, loadSummary, loadCategorySummary, loadMonthlySummary)
enumsStore.fetchEnums()
</script>

<style scoped>
.personal-totals, .personal-charts { margin-block-end: var(--spacing-4); }
.personal-section-title {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--spacing-2);
}
.personal-filters {
  display: flex;
  gap: var(--spacing-3);
  flex-wrap: wrap;
  margin-block-end: var(--spacing-3);
}
.personal-summary {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--spacing-2);
  margin-block-start: var(--spacing-3);
  padding: var(--spacing-2) var(--spacing-4);
  background: var(--fill-light);
  border-radius: var(--radius-sm);
}
.personal-summary-totals {
  display: flex;
  flex-wrap: wrap;
  gap: var(--spacing-1) var(--spacing-4);
  font-size: 14px;
}
@media (max-width: 760px) {
  .personal-totals :deep(.row) { flex-wrap: wrap; }
  .personal-totals :deep(.c4) { flex-basis: 100%; }
  .personal-totals :deep(.stat-mini-value) { overflow-wrap: anywhere; }
  .personal-charts { row-gap: var(--spacing-3); }
  .personal-section-title :deep(.el-radio-group) { flex-wrap: wrap; }
  .personal-filters :deep(.personal-range) { max-inline-size: 100%; }
  .personal-summary { padding-inline: var(--spacing-2); }
  .personal-summary :deep(.el-pagination) { flex-wrap: wrap; min-inline-size: 0; }
  .personal-summary :deep(.el-pagination__sizes) { min-inline-size: 0; max-inline-size: 100%; }
  .personal-summary :deep(.el-select) { max-inline-size: 100%; }
}
</style>
