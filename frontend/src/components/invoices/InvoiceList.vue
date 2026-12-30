<template>
  <div>
    <el-table :data="invoices" stripe v-loading="loading" style="width: 100%" :row-class-name="rowClass">
      <template #empty>
        <el-empty v-if="status === 'error'" data-testid="invoice-list-error" description="发票列表读取失败，不能当作没有发票">
          <el-button size="small" data-testid="invoice-list-retry" @click="emit('retry')">重新加载</el-button>
        </el-empty>
        <el-empty v-else-if="status === 'loading'" description="取数中…" />
        <el-empty v-else description="暂无发票记录" />
      </template>
      <el-table-column label="发票号码" min-width="170">
        <template #default="{ row }">
          <div>{{ row.invoice_no }}</div>
          <div v-if="isRedRow(row) && row.original_invoice_no" class="invoice-sub">
            原票 {{ row.original_invoice_no }}
          </div>
        </template>
      </el-table-column>
      <el-table-column prop="direction" label="方向" min-width="80" align="center">
        <template #default="{ row }">
          <span class="status-badge" :class="row.direction === 'out' ? 'primary' : 'success'">
            {{ enumsStore.getLabel('invoice_direction', row.direction) }}
          </span>
        </template>
      </el-table-column>
      <el-table-column prop="invoice_type" label="类型" min-width="80" align="center">
        <template #default="{ row }">
          <span class="status-badge" :class="row.invoice_type === 'special' ? 'warning' : 'info'">
            {{ enumsStore.getLabel('invoice_type', row.invoice_type) }}
          </span>
        </template>
      </el-table-column>
      <el-table-column prop="tax_rate" label="税率" min-width="80" align="center">
        <template #default="{ row }">
          {{ taxRateText(row) }}
        </template>
      </el-table-column>
      <el-table-column label="红冲状态" min-width="170">
        <template #default="{ row }">
          <el-tag v-if="redStatusText(row)" :type="redStatusType(row)" size="small">
            {{ redStatusText(row) }}
          </el-tag>
          <span v-else>—</span>
          <div v-if="row.red_status === 'partial' || row.red_status === 'full'" class="invoice-sub">
            已红冲 {{ formatMoney(row.red_applied_with_tax) }} / 未红冲 {{ formatMoney(row.remaining_with_tax) }}
          </div>
          <div v-if="row.red_pending_count" class="invoice-sub">
            另有 {{ row.red_pending_count }} 张草稿不计入
          </div>
        </template>
      </el-table-column>
      <el-table-column prop="amount_without_tax" label="不含税金额" min-width="120" align="right">
        <template #default="{ row }">{{ formatMoney(row.amount_without_tax) }}</template>
      </el-table-column>
      <el-table-column prop="tax_amount" label="税额" min-width="100" align="right">
        <template #default="{ row }">{{ formatMoney(row.tax_amount) }}</template>
      </el-table-column>
      <el-table-column prop="amount_with_tax" label="价税合计" min-width="120" align="right">
        <template #default="{ row }">{{ formatMoney(row.amount_with_tax) }}</template>
      </el-table-column>
      <el-table-column prop="counterparty_name" label="对方名称" min-width="150" />
      <el-table-column label="开票日期" min-width="120">
        <template #default="{ row }">{{ formatDate(row.issue_date) }}</template>
      </el-table-column>
      <el-table-column prop="certification_status" label="认证状态" min-width="100" align="center">
        <template #default="{ row }">
          <span class="status-badge" :class="certificationClass(row.certification_status)">
            {{ certificationText(row.certification_status) }}
          </span>
        </template>
      </el-table-column>
      <el-table-column label="操作" width="260" align="center" fixed="right">
        <template #default="{ row }">
          <ActionColumn :actions="buildActions(row)" @click="(key) => handleAction(key, row)" />
        </template>
      </el-table-column>
    </el-table>

    <div v-if="showTotal" class="inv-total">
      <span>筛选合计（整个筛选集，非本页）：</span>
      <span class="inv-total-item">不含税 {{ moneyText(summary && summary.amount_without_tax) }}</span>
      <span class="inv-total-item">税额 {{ moneyText(summary && summary.tax_amount) }}</span>
      <span class="inv-total-highlight">价税合计 {{ moneyText(summary && summary.amount_with_tax) }}</span>
    </div>
  </div>
</template>

<script setup>
import { formatMoney, formatDate } from '../../utils/format'
import { useEnumsStore } from '../../stores/enums'
import ActionColumn from '../ActionColumn.vue'

const props = defineProps({
  invoices: { type: Array, default: () => [] },
  loading: { type: Boolean, default: false },
  status: { type: String, default: 'success' },
  showTotal: { type: Boolean, default: true },
  // 后端按整个筛选集聚合的合计（/api/invoices 响应的 summary 字段，#180）。
  // 前端不得对 invoices（当前页）求和冒充筛选合计。
  summary: { type: Object, default: null },
  // 待办直达定位的行 id（/invoices?invoice_no= 命中后传入），非 null 时该行加 row-focus
  highlightId: { type: Number, default: null }
})

function rowClass({ row }) {
  return props.highlightId !== null && row.id === props.highlightId ? 'row-focus' : ''
}

const emit = defineEmits([
  'preview-pdf',
  'preview-image',
  'edit',
  'reverse',
  'certify',
  'create-red',
  'resume-red',
  'view-original',
  'retry'
])

const enumsStore = useEnumsStore()

function moneyText(value) {
  if (value === null || value === undefined || value === '') return '—'
  const numeric = Number(value)
  return Number.isNaN(numeric) ? '—' : `¥${formatMoney(numeric)}`
}

function certificationClass(status) {
  switch (status) {
    case 'pending': return 'warning'
    case 'certified': return 'success'
    case 'n_a': return 'info'
    default: return 'default'
  }
}

function taxRateText(row) {
  return row.tax_rate == null ? '多税率' : `${Number(row.tax_rate * 100).toFixed(0)}%`
}

function isRedRow(row) {
  return !!row?.is_red_invoice
}

function redStatusText(row) {
  switch (row?.red_status) {
    case 'partial': return '部分红冲'
    case 'full': return '全部红冲'
    case 'draft': return '红票草稿'
    case 'effective': return '红票已入账'
    default: return ''
  }
}

function redStatusType(row) {
  switch (row?.red_status) {
    case 'partial': return 'warning'
    case 'full': return 'danger'
    case 'draft': return 'info'
    case 'effective': return 'success'
    default: return 'info'
  }
}

function certificationText(status) {
  switch (status) {
    case 'pending': return '未认证'
    case 'certified': return '已认证'
    case 'n_a': return '无需认证'
    default: return status
  }
}

function buildActions(row) {
  return [
    { key: 'preview', label: '预览', type: 'info', show: !!row.pdf_path },
    { key: 'image', label: '附件', type: 'info', show: Number.isSafeInteger(row.id) && row.id>0 },
    { key: 'edit', label: '编辑', type: 'primary', show: row.can_edit === true },
    {
      key: 'red',
      label: '开红票',
      type: 'danger',
      show: !isRedRow(row) && !row.is_reversed && row.red_status !== 'full' && (row.items || []).length > 0
    },
    {key:'resume-red',label:'核对红票',type:'warning',show:isRedRow(row)&&!!row.related_original_invoice_id},
    {
      key: 'original',
      label: '原票',
      type: 'info',
      show: isRedRow(row) && !!row.related_original_invoice_id
    },
    {
      key: 'certify',
      label: '认证',
      type: 'success',
      show: !isRedRow(row) && !row.is_reversed && row.red_status !== 'full' &&
        row.direction === 'in' && row.invoice_type === 'special' && row.certification_status !== 'certified'
    }
  ]
}

function handleAction(key, row) {
  switch (key) {
    case 'preview':
      emit('preview-pdf', row.id)
      break
    case 'image':
      emit('preview-image', row)
      break
    case 'edit':
      emit('edit', row)
      break
    case 'red':
      emit('create-red', row)
      break
    case 'resume-red':
      emit('resume-red',row)
      break
    case 'original':
      emit('view-original', row.related_original_invoice_id)
      break
    case 'certify':
      emit('certify', row)
      break
  }
}
</script>

<style scoped>
:deep(tr.row-focus > td.el-table__cell) {
  background-color: var(--warning-light) !important;
}
.inv-total {
  margin-top: 12px;
  padding: 10px 16px;
  background: var(--bg-elevated);
  border-radius: 8px;
  display: flex;
  align-items: center;
  gap: 24px;
  font-size: 14px;
  color: var(--text-secondary);
}
.inv-total-item {
  font-weight: 600;
  color: var(--text-regular);
}
.inv-total-highlight {
  font-weight: 700;
  color: var(--primary);
}
.invoice-sub {
  margin-top: 2px;
  color: var(--text-secondary);
  font-size: 12px;
}
</style>
