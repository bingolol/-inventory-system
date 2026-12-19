<template>
  <div>
    <el-card shadow="never">
      <template #header>
        <PageHeader title="试算平衡表" description="选截止日期，核对借贷合计；差异存在时，回凭证查询逐笔核对，不在此页改账。" />
      </template>
      <FilterBar @search="loadData" @reset="resetFilters">
        <el-date-picker v-model="queryDate" type="date" placeholder="选择截止日期" value-format="YYYY-MM-DD" @change="loadData" />
      </FilterBar>

      <p v-if="dataLoaded && desktopVisuals" class="page-action-hint tb-date">已查询截至 {{ formatDate(result.date) }} · 金额单位：元</p>
      <div v-if="dataLoaded && !resource.empty.value" class="tb-bar" :class="balanced ? 'tb-ok' : 'tb-err'">
        <div class="tb-bar-left">
          <span class="tb-icon">{{ balanced ? '✓' : '✗' }}</span>
          <span>{{ balanced ? '借贷平衡' : '借贷不平衡' }}</span>
        </div>
        <div class="tb-bar-right">
          <span>借方 {{ formatMoney(totalDebit) }}</span>
          <span class="tb-vs">{{ balanced ? '=' : '≠' }}</span>
          <span>贷方 {{ formatMoney(totalCredit) }}</span>
        </div>
      </div>
      <div v-if="dataLoaded && !resource.empty.value" class="tb-formula">
        所有科目借方发生额之和 = 所有科目贷方发生额之和，借贷必相等
        <template v-if="!balanced">，请检查凭证录入是否有误</template>
      </div>

      <el-table :data="rows" stripe v-loading="loading" :summary-method="summaryMethod" :show-summary="dataLoaded && !resource.empty.value">
        <template #empty>
          <ReadFeedback :status="resource.status.value" :empty="resource.empty.value"
            error-text="试算平衡表读取失败，当前不能判断借贷是否平衡。" empty-text="截至所选日期暂无科目发生额"
            @retry="loadData" />
        </template>
        <el-table-column prop="code" label="科目编码" min-width="120" />
        <el-table-column prop="name" label="科目名称" min-width="200" />
        <el-table-column label="借方发生额" align="right" min-width="180">
          <template #default="{ row }">{{ formatMoney(row.debit) }}</template>
        </el-table-column>
        <el-table-column label="贷方发生额" align="right" min-width="180">
          <template #default="{ row }">{{ formatMoney(row.credit) }}</template>
        </el-table-column>
      </el-table>
    </el-card>
  </div>
</template>

<script setup>
import { computed, ref } from 'vue'
import { getTrialBalance } from '../api/finance'
import { formatDate, formatMoney } from '../utils/format'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { today } from '../utils/date'
import FilterBar from '../components/FilterBar.vue'
import PageHeader from '../components/PageHeader.vue'
import ReadFeedback from '../components/ReadFeedback.vue'
import { useDesktopVisuals } from '../composables/useDesktopVisuals'
import { useAccountStore } from '../stores/account'
import { httpReadResource } from '../composables/readAdapters'
import { decodeFields, decodeNumbers, RESOURCE_LOADING, RESOURCE_SUCCESS } from '../composables/readResource'

const queryDate = ref(today())
const desktopVisuals = useDesktopVisuals()
const accountStore = useAccountStore()
const resource = httpReadResource({
  request: async () => {
    const date = queryDate.value
    const raw = await getTrialBalance({ date })
    return { raw, date }
  },
  decode: ({ raw, date }) => {
    const fields = decodeFields(raw, { rows: 'array', balanced: 'boolean' }, { label: '试算平衡表' })
    return { ...fields, ...decodeNumbers(raw, ['total_debit', 'total_credit'], { label: '试算平衡表' }), date }
  },
  key: () => `${accountStore.currentAccountId}|${queryDate.value}`,
  isEmpty: (value) => value.rows.length === 0,
  label: '试算平衡表',
})
const result = computed(() => resource.data.value)
const loading = computed(() => resource.status.value === RESOURCE_LOADING)
const dataLoaded = computed(() => resource.status.value === RESOURCE_SUCCESS)
const rows = computed(() => dataLoaded.value ? result.value.rows : [])
const totalDebit = computed(() => result.value?.total_debit)
const totalCredit = computed(() => result.value?.total_credit)
const balanced = computed(() => result.value?.balanced)
const loadData = async () => {
  if (queryDate.value) await resource.reload()
}

const resetFilters = () => {
  queryDate.value = today()
  loadData()
}

const summaryMethod = ({ columns }) => columns.map((col, idx) => {
  if (idx === 0) return '合计'
  if (idx === 2) return formatMoney(totalDebit.value)
  if (idx === 3) return formatMoney(totalCredit.value)
  return ''
})

useAccountAwareData(loadData)
</script>

<style scoped>
.tb-date { margin-bottom: var(--spacing-2); }
.tb-bar {
  display: flex; justify-content: space-between; align-items: center;
  padding: 10px 16px; border-radius: 10px; margin-bottom: 16px; font-size: 14px;
}
.tb-ok { background: var(--success-light); color: var(--success); }
.tb-err { background: var(--danger-light); color: var(--danger); }
.tb-bar-left { display: flex; align-items: center; gap: 8px; font-weight: 600; }
.tb-icon { font-size: 18px; font-weight: 700; }
.tb-bar-right { display: flex; align-items: center; gap: 8px; font-size: 13px; }
.tb-bar-right span { font-weight: 600; }
.tb-vs { color: var(--text-placeholder); font-weight: 400 !important; }
.tb-formula { font-size: 12px; color: var(--text-placeholder); text-align: center; margin-bottom: 16px; font-family: 'Consolas', 'Monaco', monospace; }
</style>
