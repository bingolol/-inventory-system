<template>
  <section class="small-balance-sheet" aria-label="小企业资产负债表" data-testid="small-balance-sheet">
    <div class="balance-report-info">
      <div class="balance-title">
        <span>会小企01表 · 金额单位：元</span>
        <h3>资产负债表</h3>
      </div>
      <dl>
        <div><dt>会计主体</dt><dd>{{ data.taxpayer_name || '—' }}</dd></div>
        <div><dt>报表所属期</dt><dd data-testid="balance-report-period">{{ data.period_start }} 至 {{ data.period_end }}</dd></div>
        <div><dt>纳税人识别号</dt><dd>{{ data.taxpayer_id || '—' }}</dd></div>
      </dl>
    </div>
    <p class="balance-legend" id="balance-amount-legend">
      选期末或年初金额可查来源。0.00 是零；<span>—</span> 表示不适用；待确认不按零算。
    </p>
    <div class="balance-table-shell">
      <table aria-label="资产负债表金额" aria-describedby="balance-amount-legend">
        <colgroup><col class="balance-number-col" /><col /><col class="balance-value-col" /><col class="balance-value-col" /></colgroup>
        <thead><tr><th scope="col">行次</th><th scope="col">项目</th><th scope="col">期末余额</th><th scope="col">年初余额</th></tr></thead>
        <tbody v-for="group in groups" :key="group.id">
          <tr class="balance-group">
            <th scope="rowgroup" colspan="4">{{ group.title }}</th>
          </tr>
          <tr v-for="row in group.rows" :key="row.line_no" :data-line="row.line_no"
            :class="{ 'balance-subitem': SUBITEM_LINES.has(row.line_no), 'balance-subtotal': SUBTOTAL_LINES.has(row.line_no), 'balance-total': TOTAL_LINES.has(row.line_no) }">
            <td class="balance-index">{{ row.line_no }}</td>
            <th scope="row" class="balance-item">{{ row.name }}</th>
            <td v-for="column in COLUMNS" :key="column.amount" class="balance-value">
              <button type="button" class="cwbb-amount-link" :class="`balance-value--${amountTone(row[column.amount], row[column.status])}`"
                :aria-label="traceAria('balance_sheet', row, column.amount)"
                @click="$emit('trace', row, column.amount)">
                <span>{{ reportAmount(row[column.amount], row[column.status]) }}</span><span aria-hidden="true" class="balance-chevron">›</span>
              </button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>
</template>

<script setup>
import { computed } from 'vue'

const props = defineProps({
  data: { type: Object, required: true },
  reportAmount: { type: Function, required: true },
  traceAria: { type: Function, required: true },
})
defineEmits(['trace'])

// 仅为会小企01官方行次加阅读分组；报表行、金额、状态和顺序始终来自接口。
const GROUPS = [
  { first: 1, id: 'current-assets', title: '资产 · 流动资产' },
  { first: 16, id: 'non-current-assets', title: '资产 · 非流动资产' },
  { first: 31, id: 'current-liabilities', title: '负债 · 流动负债' },
  { first: 42, id: 'non-current-liabilities', title: '负债 · 非流动负债' },
  { first: 48, id: 'equity', title: '所有者权益' },
]
const SUBITEM_LINES = new Set([10, 11, 12, 13, 19])
const SUBTOTAL_LINES = new Set([15, 29, 41, 46, 47, 52])
const TOTAL_LINES = new Set([30, 53])
const COLUMNS = [
  { amount: 'end_amount', status: 'end_status' },
  { amount: 'start_amount', status: 'start_status' },
]

const groups = computed(() => {
  const grouped = []
  for (const row of props.data.balance_sheet || []) {
    const group = GROUPS.findLast(entry => row.line_no >= entry.first) || GROUPS[0]
    const previous = grouped.at(-1)
    if (previous?.id === group.id) previous.rows.push(row)
    else grouped.push({ ...group, rows: [row] })
  }
  return grouped
})

function amountTone(value, status) {
  if (status === 'not_applicable') return 'na'
  if (value == null) return 'pending'
  return Number(value) === 0 ? 'zero' : 'money'
}
</script>

<style scoped>
.small-balance-sheet { width: min(100%, 740px); min-width: 0; color: var(--text-primary); }
.balance-report-info {
  display: flex; align-items: end; justify-content: space-between; gap: 14px 28px; flex-wrap: wrap;
  padding: 11px 14px; border: 1px solid var(--border-color); border-top: 2px solid var(--primary);
  border-radius: 6px; background: var(--fill-lighter);
}
.balance-title span { font-size: 12px; color: var(--el-text-color-secondary); }
.balance-title h3 { margin: 2px 0 0; font-size: 23px; line-height: 1.2; letter-spacing: .035em; }
.balance-report-info dl { margin: 0; }
.balance-report-info dl > div { display: grid; grid-template-columns: 87px minmax(0, 1fr); gap: 7px; font-size: 13px; line-height: 1.5; }
.balance-report-info dt { color: var(--el-text-color-secondary); }
.balance-report-info dd { margin: 0; min-width: 0; overflow-wrap: anywhere; }
.balance-legend { margin: 8px 2px 9px; color: var(--el-text-color-secondary); font-size: 12px; line-height: 1.55; }
.balance-legend span { white-space: nowrap; }
.balance-table-shell { border: 1px solid var(--border-color); border-radius: 6px; overflow-x: auto; }
.balance-table-shell table { table-layout: fixed; border-collapse: collapse; width: 100%; min-width: 290px; font-size: 13px; }
.balance-number-col { width: 49px; }
.balance-value-col { width: 144px; }
.balance-table-shell th, .balance-table-shell td { border-bottom: 1px solid var(--border-light); text-align: left; }
.balance-table-shell thead th { padding: 7px 10px; font-size: 12px; background: var(--fill-light); }
.balance-table-shell thead th:first-child, .balance-table-shell .balance-index { text-align: center; }
.balance-table-shell thead th:nth-child(n+3) { text-align: right; padding-right: 26px; }
.balance-index { color: var(--el-text-color-secondary); font-variant-numeric: tabular-nums; font-size: 12px; }
.balance-item { padding: 5px 10px; line-height: 1.35; font-weight: 500; overflow-wrap: anywhere; }
.balance-group th {
  padding: 5px 10px; color: var(--text-primary); font-size: 12px; font-weight: 700;
  background: var(--fill-lighter); border-block: 1px solid var(--border-color);
}
.balance-subitem .balance-item { padding-left: 23px; color: var(--el-text-color-secondary); }
.balance-subtotal > * { background: var(--fill-lighter); font-weight: 640; }
.balance-total > * { background: var(--fill-light); border-top: 1px solid var(--primary); font-weight: 700; }
.balance-value { padding: 0; }
.balance-table-shell tbody tr[data-line]:hover > * { background: var(--el-fill-color-lighter); }
.cwbb-amount-link {
  border: 0; background: transparent; color: var(--text-primary); width: 100%; min-height: 32px;
  display: flex; justify-content: flex-end; align-items: center; gap: 8px; padding: 4px 8px;
  font: inherit; cursor: pointer; white-space: nowrap; font-variant-numeric: tabular-nums;
}
.balance-chevron { color: var(--el-text-color-secondary); width: 9px; text-align: center; }
.balance-value--na, .balance-value--zero { color: var(--el-text-color-secondary); }
.balance-value--pending { color: var(--warning); }
.cwbb-amount-link:hover, .cwbb-amount-link:focus-visible { color: var(--primary); background: var(--el-color-primary-light-9); }
.cwbb-amount-link:focus-visible { outline: 2px solid var(--primary); outline-offset: -2px; }
@media (max-width: 600px) {
  .balance-report-info { padding: 8px 9px; gap: 8px; }
  .balance-value-col { width: 82px; }
  .balance-number-col { width: 32px; }
  .balance-table-shell table { min-width: 226px; font-size: 12px; }
  .balance-table-shell thead th { padding: 5px 3px; }
  .balance-table-shell thead th:nth-child(n+3) { padding-right: 13px; }
  .balance-item { padding-inline: 5px; }
  .balance-subitem .balance-item { padding-inline-start: 11px; }
  .cwbb-amount-link { padding: 3px; gap: 4px; }
  .balance-chevron { width: 6px; }
}
</style>
