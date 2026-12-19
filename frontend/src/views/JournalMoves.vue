<template>
  <div>
    <el-card shadow="never">
      <template #header>
        <PageHeader title="会计凭证" description="按会计日期和凭证类型查找；打开凭证可核对科目、借方、贷方与摘要。" />
      </template>
      <FilterBar hint="凭证由原业务单据生成。查询和查看明细不会改变凭证。" @search="search" @reset="reset">
        <el-date-picker v-model="filters.date_from" type="date" placeholder="开始日期" value-format="YYYY-MM-DD" @change="search" style="width:150px;" />
        <el-date-picker v-model="filters.date_to" type="date" placeholder="结束日期" value-format="YYYY-MM-DD" @change="search" style="width:150px;" />
        <el-select v-model="filters.move_type" placeholder="凭证类型" clearable style="width:140px;" @change="search">
          <el-option v-for="opt in typeOptions" :key="opt.value" :label="opt.label" :value="opt.value" />
        </el-select>
      </FilterBar>

      <el-table :data="list" stripe v-loading="loading" @row-click="openDetail" class="jm-table">
        <template #empty>
          <ReadFeedback :status="status" empty
            :data-testid="status === RESOURCE_ERROR ? 'list-error' : undefined"
            error-text="凭证列表读取失败，不能当作没有凭证" empty-text="没有符合当前筛选的凭证" @retry="loadData" />
        </template>
        <el-table-column prop="id" label="凭证号" min-width="108">
          <template #default="{ row }">
            <el-button v-if="desktopVisuals" link type="primary" :aria-label="`查看凭证 ${row.id}`"
              @click.stop="openDetail(row)">{{ row.id }}</el-button>
            <span v-else>{{ row.id }}</span>
          </template>
        </el-table-column>
        <el-table-column label="凭证类型" min-width="110">
          <template #default="{ row }">{{ typeLabel(row.move_type) }}</template>
        </el-table-column>
        <el-table-column prop="name" label="凭证名称" min-width="200" show-overflow-tooltip />
        <el-table-column label="会计日期" min-width="100">
          <template #default="{ row }">{{ formatDate(row.date) }}</template>
        </el-table-column>
        <el-table-column label="创建时间" min-width="140">
          <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
        </el-table-column>
        <el-table-column prop="amount_total" label="金额" min-width="120" align="right">
          <template #default="{ row }"><span class="jm-amount">{{ formatMoney(row.amount_total) }}</span></template>
        </el-table-column>
        <el-table-column label="状态" min-width="70" align="center">
          <template #default="{ row }">
            <span class="status-badge" :class="row.state === 'posted' ? 'success' : 'warning'">{{ row.state === 'posted' ? '已过账' : '草稿' }}</span>
          </template>
        </el-table-column>
      </el-table>

      <div class="pagination-bar">
        <el-pagination v-model:current-page="pagination.page.value" v-model:page-size="pagination.pageSize.value" :total="pagination.total.value" :page-sizes="[10,20,50]" layout="total, sizes, prev, pager, next" @current-change="loadData" @size-change="pagination.onSizeChange" />
      </div>
    </el-card>

    <el-drawer v-model="drawerVisible" class="jm-review-drawer" :title="detail ? `凭证 ${detail.id}` : '凭证详情'" :size="desktopVisuals ? 'min(760px, 84vw)' : 'min(600px, 100vw)'">
      <template v-if="detail">
        <div class="jm-detail-top" data-testid="journal-detail-review">
          <div class="jm-detail-heading">
            <span class="status-badge" :class="detail.state === 'posted' ? 'success' : 'warning'">{{ detail.state === 'posted' ? '已过账' : '草稿' }}</span>
            <strong>{{ typeLabel(detail.move_type) }}</strong>
            <span v-if="accountStore.currentAccount?.name" class="jm-ledger">账本：{{ accountStore.currentAccount.name }}</span>
          </div>
          <dl class="jm-detail-facts">
            <div><dt>会计日期</dt><dd>{{ formatDate(detail.date) }}</dd></div>
            <div><dt>凭证金额</dt><dd class="jm-amount">¥{{ formatMoney(detail.amount_total) }}</dd></div>
            <div v-if="detail.name"><dt>凭证名称</dt><dd>{{ detail.name }}</dd></div>
            <div v-if="detail.created_at"><dt>创建时间</dt><dd>{{ formatDateTime(detail.created_at) }}</dd></div>
          </dl>
        </div>

        <el-table :data="detail.lines" stripe size="small" :summary-method="detailSummary" show-summary class="jm-lines" aria-label="凭证借贷分录">
          <el-table-column prop="account_code" label="科目编码" min-width="92" />
          <el-table-column prop="account_name" label="科目名称" min-width="142" />
          <el-table-column label="借方" align="right" min-width="126">
            <template #default="{ row }"><span class="jm-amount" :class="{ 'jm-zero': Number(row.debit) === 0 }">{{ formatMoney(row.debit) }}</span></template>
          </el-table-column>
          <el-table-column label="贷方" align="right" min-width="126">
            <template #default="{ row }"><span class="jm-amount" :class="{ 'jm-zero': Number(row.credit) === 0 }">{{ formatMoney(row.credit) }}</span></template>
          </el-table-column>
        </el-table>
      </template>
      <ReadFeedback v-else :status="detailResource.status.value"
        error-text="凭证明细读取失败。未展示旧凭证，请重试。" empty-text="暂无可展示的凭证"
        @retry="openById(selectedMoveId)" />
    </el-drawer>
  </div>
</template>

<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { getJournalMoves, getJournalMove } from '../api/finance'
import { formatMoney, formatDate, formatDateTime } from '../utils/format'
import { handleError } from '../api/index'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { useList } from '../composables/useList.js'
import FilterBar from '../components/FilterBar.vue'
import PageHeader from '../components/PageHeader.vue'
import ReadFeedback from '../components/ReadFeedback.vue'
import { useDesktopVisuals } from '../composables/useDesktopVisuals'
import { useAccountStore } from '../stores/account'
import { httpReadResource } from '../composables/readAdapters'
import { decodeFields, RESOURCE_ERROR } from '../composables/readResource'

const { list, loading, status, filters, pagination, loadData, search, reset } = useList({
  api: { getList: getJournalMoves },
  defaultFilters: { date_from: '', date_to: '', move_type: '' },
  buildParams: (f) => {
    const params = {}
    if (f.move_type) params.move_type = f.move_type
    if (f.date_from) params.date_from = f.date_from
    if (f.date_to) params.date_to = f.date_to
    return params
  },
  onError: (e) => handleError(e, { defaultMsg: '加载凭证列表失败，请检查所选时间范围是否有凭证数据' })
})

const drawerVisible = ref(false)
const selectedMoveId = ref(null)
const desktopVisuals = useDesktopVisuals()
const accountStore = useAccountStore()
const detailResource = httpReadResource({
  request: () => getJournalMove(selectedMoveId.value),
  decode: (raw) => {
    decodeFields(raw, { lines: 'array' }, { label: '凭证明细' })
    return raw
  },
  key: () => `${accountStore.currentAccountId}|${selectedMoveId.value}`,
  label: '凭证明细',
})
const detail = computed(() => detailResource.data.value)

// 凭证深链：/finance/books?tab=journal&move_id=N 直接打开详情。
// 同一路由下的子组件可直接读 route.query；详情关闭时清掉 move_id，
// 避免刷新后反复弹出。深链目标不存在时明确提示，不静默。
const route = useRoute()
const router = useRouter()

function showMoveNotFound() {
  selectedMoveId.value = null
  detailResource.invalidate()
  drawerVisible.value = false
  // 不区分另一账本和不存在，也不展示服务器可能附带的细节。
  handleError({ response: { status: 404 } }, { defaultMsg: '凭证不存在或不属于当前账本' })
  if (route.query.move_id) router.replace({ query: { ...route.query, move_id: undefined } })
}

async function openById(id) {
  const moveId = Number(id)
  if (!Number.isSafeInteger(moveId) || moveId <= 0) {
    showMoveNotFound()
    return
  }
  selectedMoveId.value = moveId
  drawerVisible.value = true
  await detailResource.reload()
  if (detailResource.status.value !== RESOURCE_ERROR || selectedMoveId.value !== moveId) return
  const error = detailResource.error.value
  // 取数资源公开的是归一化错误，不再是 Axios 的 response 对象。
  if (error?.status === 404) showMoveNotFound()
}

onMounted(() => {
  if (route.query.move_id) openById(route.query.move_id)
})

// 组件已挂载后再次深链（同路由复用实例，如费用页再点一次「查看凭证」）：
// query 变化时打开对应凭证；关闭详情清参数引起的 undefined 变化不处理
watch(() => route.query.move_id, (moveId) => {
  if (moveId) openById(moveId)
})

watch(drawerVisible, (open) => {
  // 缺失凭证已清参数；正常关窗不残留链接。
  if (!open && selectedMoveId.value !== null && route.query.move_id) {
    router.replace({ query: { ...route.query, move_id: undefined } })
  }
})

const typeOptions = [
  { value: '', label: '全部' },
  { value: 'sale_order', label: '销售订单' },
  { value: 'purchase_order', label: '采购订单' },
  { value: 'receipt', label: '收款' },
  { value: 'payment', label: '付款' },
  { value: 'expense', label: '费用' },
  { value: 'depreciation', label: '计提折旧' },
  { value: 'asset_disposal', label: '资产处置' },
  { value: 'fixed_asset_purchase', label: '固定资产采购' },
  { value: 'opening_balance', label: '期初余额' },
  { value: 'cash_flow', label: '现金流' },
]

const typeLabel = (type) => {
  const map = {}
  for (const opt of typeOptions) map[opt.value] = opt.label
  return map[type] || type || '-'
}

const openDetail = (row) => openById(row.id)

watch(() => accountStore.currentAccountId, () => {
  selectedMoveId.value = null
  detailResource.invalidate()
  drawerVisible.value = false
})

const detailSummary = ({ columns }) => {
  if (!detail.value) return columns.map(() => '')
  let totalDebit = 0, totalCredit = 0
  for (const line of detail.value.lines || []) {
    totalDebit += Number(line.debit || 0)
    totalCredit += Number(line.credit || 0)
  }
  return columns.map((col, idx) => {
    if (idx === 0) return '合计'
    if (idx === 2) return formatMoney(totalDebit)
    if (idx === 3) return formatMoney(totalCredit)
    return ''
  })
}

useAccountAwareData(() => search())
</script>

<style scoped>
.jm-table { cursor: pointer; }
.jm-detail-top {
  background: var(--bg-elevated);
  border: 1px solid var(--border-light);
  border-radius: var(--radius-sm);
  padding: var(--spacing-3) var(--spacing-4);
}
.jm-detail-heading { display: flex; align-items: center; gap: var(--spacing-2); flex-wrap: wrap; margin-bottom: var(--spacing-2); }
.jm-ledger { margin-inline-start: auto; color: var(--text-secondary); overflow-wrap: anywhere; }
.jm-detail-facts { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: var(--spacing-2) var(--spacing-4); margin: 0; }
.jm-detail-facts div { display: grid; grid-template-columns: 5em minmax(0, 1fr); align-items: baseline; gap: var(--spacing-2); font-size: 14px; line-height: 1.5; }
.jm-detail-facts dt { color: var(--text-secondary); }
.jm-detail-facts dd { margin: 0; color: var(--text-primary); overflow-wrap: anywhere; }
.jm-amount { white-space: nowrap; font-variant-numeric: tabular-nums; font-weight: 600; }
.jm-zero { color: var(--text-secondary); font-weight: 400; }
.jm-lines { margin-block-start: var(--spacing-3); }
.jm-lines :deep(.el-table__footer .cell) { white-space: nowrap; font-variant-numeric: tabular-nums; font-weight: 600; }
.jm-review-drawer :deep(.el-drawer__header) { margin-block-end: var(--spacing-2); }
@media (max-width: 580px) {
  .jm-detail-facts { grid-template-columns: minmax(0, 1fr); }
}
</style>
