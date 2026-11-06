<template>
  <div class="fill-list" data-testid="report-fill-list">
    <div v-if="!fill" class="fill-empty">
      <el-empty :description="loading ? '正在读取照填清单…' : '请先选择报表类型和日期后查询'" />
    </div>
    <template v-else>
      <StatCards :items="summaryItems" />
      <p class="fill-period">{{ fill.period_start }} 至 {{ fill.period_end }} · 单位：{{ fill.unit }}</p>

      <div v-if="fill.precheck?.issues?.length" class="fill-precheck" role="status">
        <strong>报表还有待核对项目（照填清单不因此改数）：</strong>
        <ul>
          <li v-for="issue in fill.precheck.issues.slice(0, 5)" :key="issue.code + (issue.item || '')">
            {{ issue.message }}
          </li>
        </ul>
        <p v-if="fill.precheck.issues.length > 5">另有 {{ fill.precheck.issues.length - 5 }} 项，请在报表页查看。</p>
      </div>

      <div v-if="fill.tax_payment_mismatch?.has_mismatch" class="fill-precheck" role="status" data-testid="fill-tax-mismatch">
        <strong>申报与缴款未匹配（差异只展示，不自动补税、退税或抵减）：</strong>
        <ul>
          <li v-for="difference in fill.tax_payment_mismatch.differences" :key="difference.key">
            {{ difference.label }}：{{ displayAmount(difference.amount) }}（{{ difference.explanation }}）
          </li>
        </ul>
        <p>小企业资产负债表「应交税费」项目可以反映未交或多交税费；具体差异需结合事实判断，本清单不改任何报表数字。</p>
      </div>

      <div class="filter-bar fill-toolbar no-print">
        <el-select :model-value="compareChoice" aria-label="对照版本" class="fill-compare-select"
          @update:model-value="$emit('update:compareChoice', $event)">
          <el-option label="自动对照最近同属期版本" value="auto" />
          <el-option label="不对照旧版本" :value="0" />
          <el-option v-for="version in versions" :key="version.id"
            :label="`版本${version.id} · ${version.period_start}至${version.period_end}`" :value="version.id" />
        </el-select>
        <span class="fill-compare-hint">{{ compareHint }}</span>
        <el-select v-model="statementFilter" aria-label="报表筛选" class="fill-statement-select">
          <el-option label="全部报表" value="" />
          <el-option v-for="(label, key) in STATEMENT_LABELS" :key="key" :label="label" :value="key" />
        </el-select>
        <el-select v-model="statusFilter" aria-label="状态筛选" class="fill-status-select">
          <el-option label="全部状态" value="" />
          <el-option label="有差异" value="changed" />
          <el-option label="待确认" value="pending" />
          <el-option label="有警告" value="warning" />
        </el-select>
        <el-input v-model="keyword" placeholder="搜索项目或行次" clearable class="fill-keyword" />
        <el-button :disabled="!filteredRows.length" @click="copyList">复制清单</el-button>
        <el-button :disabled="!filteredRows.length" @click="printList">打印</el-button>
      </div>

      <div class="fill-print-title">报表照填清单 · {{ fill.period_start }} 至 {{ fill.period_end }}</div>
      <el-table :data="filteredRows" border size="small" class="fill-table"
        empty-text="当前期间没有需要照填的行">
        <el-table-column prop="statement_label" label="表名" min-width="170" />
        <el-table-column label="属期" min-width="150">
          <template #default> {{ fill.period_start }} 至 {{ fill.period_end }} </template>
        </el-table-column>
        <el-table-column prop="line_no" label="行次" min-width="64" align="center" />
        <el-table-column prop="name" label="项目" min-width="150" show-overflow-tooltip />
        <el-table-column prop="column_label" label="列名" min-width="90" />
        <el-table-column prop="unit" label="单位" min-width="60" />
        <el-table-column label="建议值" min-width="132" align="right">
          <template #default="{ row }">
            <span class="money" :class="{ 'fill-pending-text': row.value_status !== 'known' }">
              {{ row.suggested_value === null || row.suggested_value === undefined || row.suggested_value === ''
                ? '—' : displayAmount(row.suggested_value) }}
            </span>
            <span v-if="row.value_status !== 'known'" class="status-badge warning fill-pending-tag">待确认</span>
          </template>
        </el-table-column>
        <el-table-column label="来源" min-width="190" show-overflow-tooltip>
          <template #default="{ row }">
            <el-button v-if="row.value_status === 'known' && !(row.source_links || []).length"
              link type="primary" size="small" class="fill-source-drill"
              @click="$emit('open-trace', row.trace, row)">
              {{ fillSourceText(row) }}
            </el-button>
            <span v-else :class="{ 'fill-pending-text': row.value_status !== 'known' }">
              {{ fillSourceText(row) }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="旧值→新值" min-width="210">
          <template #default="{ row }">
            <span :class="{ 'fill-changed': row.changed }">
              {{ oldToNew(row, fill.compare_version_id !== null) }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="理由" min-width="220" show-overflow-tooltip>
          <template #default="{ row }">{{ row.reason || '—' }}</template>
        </el-table-column>
        <el-table-column label="操作" width="80" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" size="small" @click="$emit('open-trace', row.trace, row)">
              下钻
            </el-button>
          </template>
        </el-table-column>
      </el-table>
      <p class="fill-footnote">“待确认”不是 0；来源缺失时请先核对凭证、业务事实或原件，再决定如何填写。清单只读，不修改账务。</p>
    </template>
  </div>
</template>

<script setup>
import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus'
import StatCards from './StatCards.vue'
import { handleError } from '../utils/errorHandler'
import {
  STATEMENT_LABELS, copyText, displayAmount, fillRowsToTsv, fillSourceText, filterFillRows,
  oldToNew,
} from '../utils/reportFill'

const props = defineProps({
  fill: { type: Object, default: null },
  versions: { type: Array, default: () => [] },
  compareChoice: { type: [String, Number], default: 'auto' },
  loading: { type: Boolean, default: false },
})
defineEmits(['update:compareChoice', 'open-trace'])

const statementFilter = ref('')
const statusFilter = ref('')
const keyword = ref('')

const filteredRows = computed(() => filterFillRows(props.fill?.rows || [], {
  statement: statementFilter.value,
  status: statusFilter.value,
  keyword: keyword.value,
}))

const summaryItems = computed(() => [
  { label: '共需照填', value: props.fill?.counts.rows ?? 0, subtitle: '格' },
  { label: '有差异', value: props.fill?.counts.changed ?? 0, color: 'danger' },
  { label: '待确认', value: props.fill?.counts.pending ?? 0, color: 'warning' },
  { label: '有警告', value: props.fill?.counts.warning_cells ?? 0, color: 'primary' },
])

const compareHint = computed(() => {
  if (!props.fill) return ''
  if (props.compareChoice === 0) return '不对照旧版本，旧值显示—'
  if (props.fill.compare_version_id) return `当前对照版本${props.fill.compare_version_id}`
  return '没有可对照的同属期版本'
})

async function copyList() {
  try {
    await copyText(fillRowsToTsv(filteredRows.value, props.fill))
    ElMessage.success(`已复制 ${filteredRows.value.length} 行清单，可直接粘贴到表格`)
  } catch (error) {
    ElMessage.error(handleError(error, { defaultMsg: '复制失败，请手动选择表格内容' }).message)
  }
}

function printList() {
  window.print()
}
</script>

<style scoped>
.fill-list { padding: 4px 0; }
.fill-empty { padding: 24px 0; }
.fill-period { margin: 8px 0 0; color: var(--text-placeholder); }
.fill-precheck {
  margin: 12px 0; padding: 10px 14px; border-radius: 6px;
  background: var(--el-color-warning-light-9); color: var(--el-color-warning-dark-2);
}
.fill-precheck ul { margin: 6px 0 0; padding-left: 20px; }
.fill-precheck p { margin: 6px 0 0; }
.fill-toolbar { margin-bottom: 12px; }
.fill-compare-select { width: 230px; }
.fill-statement-select { width: 170px; }
.fill-status-select { width: 130px; }
.fill-keyword { width: 190px; }
.fill-compare-hint { color: var(--text-placeholder); font-size: 12px; }
.fill-table { margin-top: 4px; }
.fill-pending-text { color: var(--el-color-warning-dark-2); }
.fill-pending-tag { margin-left: 4px; }
.fill-changed { color: var(--el-color-danger); font-weight: 600; }
.fill-footnote { margin-top: 8px; color: var(--text-placeholder); font-size: 12px; line-height: 1.6; }
.fill-print-title { display: none; font-size: 18px; font-weight: 600; margin-bottom: 10px; }
</style>

<style>
@media print {
  body * { visibility: hidden; }
  .fill-list, .fill-list * { visibility: visible; }
  .fill-list { position: absolute; left: 0; top: 0; width: 100%; }
  .no-print { display: none !important; }
  .fill-print-title { display: block !important; }
}
</style>
