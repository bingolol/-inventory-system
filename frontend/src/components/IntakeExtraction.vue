<template>
  <section class="extraction" aria-label="本机提取候选">
    <h3>本机提取候选</h3>
    <p class="extraction-next"><strong>先对照原件，再带入空白字段。</strong><br />候选尚未确认。带入不会覆盖已填写的值，也不会入账；核对后再保存草稿。</p>
    <p v-for="warning in result.warnings" :key="warning" class="extraction-warning">{{ warning }}</p>
    <div v-if="Object.keys(result.fields).length" class="extraction-scroll">
      <h4>票面字段</h4>
      <table>
        <thead><tr><th>字段</th><th>候选值</th><th>来源</th></tr></thead>
        <tbody>
          <tr v-for="(candidate, field) in result.fields" :key="field">
            <th scope="row">{{ fieldLabel(field) }}</th>
            <td>{{ valueLabel(field, candidate.value) }}</td>
            <td class="extraction-source"><details><summary>第{{ candidate.page }}页</summary><pre>{{ candidate.text }}</pre></details></td>
          </tr>
        </tbody>
      </table>
    </div>
    <div v-if="result.items.length" class="extraction-scroll">
      <h4>票面明细候选</h4>
      <table>
        <thead><tr><th>项目</th><th>数量</th><th>金额</th><th>税率</th><th>税额</th><th>来源</th></tr></thead>
        <tbody><tr v-for="(item, index) in result.items" :key="index">
          <th scope="row">{{ item.name }}</th><td class="extraction-number">{{ item.quantity }}</td><td class="extraction-number">{{ item.amount_without_tax }}</td>
          <td class="extraction-number">{{ percentText(item.tax_rate) }}</td><td class="extraction-number">{{ item.tax_amount }}</td>
          <td class="extraction-source"><details><summary>第{{ item.page }}页</summary><pre>{{ item.text }}</pre></details></td>
        </tr></tbody>
      </table>
    </div>
    <div class="extraction-action">
      <p>带入前可逐字段核对页码；保存前仍能修改。</p>
      <el-button plain type="primary" :disabled="!Object.keys(result.fields).length"
        @click="$emit('apply', result.fields)">填入空白字段</el-button>
    </div>
    <details v-if="result.pages.length" class="extracted-text">
      <summary>查看提取原文</summary>
      <div v-for="page in result.pages" :key="page.page"><h4>第{{ page.page }}页</h4><pre>{{ page.text }}</pre></div>
    </details>
  </section>
</template>

<script setup>
defineProps({ result: { type: Object, required: true } })
defineEmits(['apply'])
const labels = {
  invoice_no: '发票号码', issue_date: '开票日期', invoice_type: '发票类型',
  seller_name: '销售方名称', buyer_name: '购买方名称', seller_tax_id: '销售方税号', buyer_tax_id: '购买方税号',
  amount_with_tax: '价税合计', amount_without_tax: '不含税合计', tax_amount: '税额合计', tax_rate: '税率',
}
function fieldLabel(field) { return labels[field] || field }
// 票面税率可能含 1.5% 等非整值；直接 *100 会带出 7.000000000000001 这类浮点尾巴
function percentText(value) {
  const num = Number(value)
  if (value === null || value === undefined || Number.isNaN(num)) return '—'
  return `${Number((num * 100).toFixed(4))}%`
}
function valueLabel(field, value) {
  if (field === 'invoice_type') return value === 'special' ? '专用发票' : '普通发票'
  if (field === 'tax_rate') return percentText(value)
  return value
}
</script>

<style scoped>
.extraction { border-bottom: 1px solid var(--el-border-color); padding-bottom: 13px; margin-bottom: 14px; color: var(--el-text-color-primary); }
.extraction h3 { margin: 0 0 5px; font-size: 16px; }
.extraction h4 { margin: 4px 0 5px; font-size: 13px; }
.extraction p { line-height: 1.5; font-size: 13px; }
.extraction-next { margin: 0 0 9px; color: var(--text-regular); }
.extraction-warning { font-weight: 600; color: var(--warning); margin: 3px 0; }
.extraction-scroll { overflow-x: auto; margin-bottom: 11px; }
table { border-collapse: collapse; width: 100%; font-size: 13px; }
thead { background: var(--el-fill-color-light); }
th, td { padding: 5px 7px; border-bottom: 1px solid var(--el-border-color-lighter); text-align: left; vertical-align: top; overflow-wrap: anywhere; }
td.extraction-number { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
.extraction-source { width: 28%; min-width: 85px; }
pre { white-space: pre-wrap; overflow-wrap: anywhere; font: inherit; max-height: 200px; overflow-y: auto; margin: 4px 0 0; }
summary { cursor: pointer; color: var(--primary); text-underline-offset: 3px; }
summary:hover { text-decoration: underline; }
summary:focus-visible { outline: 2px solid var(--primary); outline-offset: 2px; }
.extraction-action { display: flex; align-items: center; justify-content: space-between; gap: 6px 12px; flex-wrap: wrap; padding-top: 3px; }
.extraction-action p { margin: 0; color: var(--el-text-color-secondary); font-size: 12px; }
.extracted-text { margin-top: 7px; font-size: 13px; }
</style>
