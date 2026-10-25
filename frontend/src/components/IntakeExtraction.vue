<template>
  <section class="extraction" aria-label="本机提取候选">
    <h3>本机提取候选</h3>
    <p>候选尚未确认。请对照原件核对，填入表单后仍需保存；此操作不会入账。</p>
    <p v-for="warning in result.warnings" :key="warning" class="extraction-warning">{{ warning }}</p>
    <div v-if="Object.keys(result.fields).length" class="extraction-scroll">
      <table>
        <thead><tr><th>字段</th><th>候选值</th><th>来源</th></tr></thead>
        <tbody>
          <tr v-for="(candidate, field) in result.fields" :key="field">
            <th scope="row">{{ fieldLabel(field) }}</th>
            <td>{{ valueLabel(field, candidate.value) }}</td>
            <td><details><summary>第{{ candidate.page }}页</summary><pre>{{ candidate.text }}</pre></details></td>
          </tr>
        </tbody>
      </table>
    </div>
    <div v-if="result.items.length" class="extraction-scroll">
      <h4>票面明细候选</h4>
      <table>
        <thead><tr><th>项目</th><th>数量</th><th>金额</th><th>税率</th><th>税额</th><th>来源</th></tr></thead>
        <tbody><tr v-for="(item, index) in result.items" :key="index">
          <td>{{ item.name }}</td><td>{{ item.quantity }}</td><td>{{ item.amount_without_tax }}</td>
          <td>{{ percentText(item.tax_rate) }}</td><td>{{ item.tax_amount }}</td>
          <td><details><summary>第{{ item.page }}页</summary><pre>{{ item.text }}</pre></details></td>
        </tr></tbody>
      </table>
    </div>
    <el-button :disabled="!Object.keys(result.fields).length" @click="$emit('apply', result.fields)">填入空白字段</el-button>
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
.extraction { border-bottom: 1px solid var(--el-border-color); padding-bottom: 20px; margin-bottom: 20px; color: var(--el-text-color-primary); }
.extraction h3 { margin: 0 0 8px; font-size: 16px; }
.extraction p { line-height: 1.6; }
.extraction-warning { font-weight: 600; }
.extraction-scroll { overflow-x: auto; margin-bottom: 16px; }
table { border-collapse: collapse; width: 100%; font-size: 14px; }
th, td { padding: 8px; border-bottom: 1px solid var(--el-border-color-lighter); text-align: left; vertical-align: top; }
pre { white-space: pre-wrap; overflow-wrap: anywhere; font: inherit; max-height: 280px; overflow-y: auto; }
summary { cursor: pointer; }
.extracted-text { margin-top: 16px; }
</style>
