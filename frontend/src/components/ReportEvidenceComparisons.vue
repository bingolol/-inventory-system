<template>
  <section class="evidence-comparisons">
    <div v-for="comparison in version.history_comparisons" :key="comparison.evidence_id" data-testid="history-comparisons">
      <h4>历史报表对照 · 资料{{ comparison.evidence_id }} · 核对第{{ comparison.revision }}版</h4>
      <p>{{ comparison.effect }} 差额＝原件换算金额－对应账面金额；下表均为元。</p>
      <el-table :data="comparison.rows" border size="small">
        <el-table-column label="报表／项目" min-width="180"><template #default="{ row }">{{ statements[row.statement] }} · {{ row.name }} · {{ columns[row.column] }}</template></el-table-column>
        <el-table-column v-for="(label, key) in historyColumns" :key="key" :label="label" min-width="120" align="right"><template #default="{ row }"><span class="money">{{ row[key] ?? '待核实' }}</span></template></el-table-column>
        <el-table-column prop="source" label="原件位置" min-width="160" />
      </el-table>
    </div>
    <div v-for="metrics in version.metric_comparisons" :key="metrics.evidence_id">
      <h4>季度资产与所得税 · 资料{{ metrics.evidence_id }}</h4>
      <p>{{ metrics.assets.note }}</p>
      <p>缺少季度：{{ metrics.assets.missing_quarters.map(q => `第${q}季`).join('、') || '无' }}；原件季度平均资产：<span class="money">{{ metrics.assets.external_average ?? '待核实' }}</span> 元。</p>
      <p>平均资产＝各季（期初＋期末）之和÷季度数÷2；单位换算：万元×10,000＝元。</p>
      <el-table v-if="metrics.assets.rows.length" :data="metrics.assets.rows" border size="small">
        <el-table-column label="季度／时点" min-width="120"><template #default="{ row }">第{{ row.quarter }}季 {{ row.column === 'opening_amount' ? '期初' : '期末' }}</template></el-table-column>
        <el-table-column v-for="(label, key) in assetColumns" :key="key" :label="label" min-width="120" align="right"><template #default="{ row }"><span class="money">{{ row[key] ?? '待核实' }}</span></template></el-table-column>
        <el-table-column prop="source" label="原件位置" min-width="160" />
      </el-table>
      <el-table v-if="metrics.taxes.length" :data="metrics.taxes" border size="small">
        <el-table-column prop="label" label="独立核对事项" min-width="170" />
        <el-table-column v-for="(label, key) in taxColumns" :key="key" :label="label" min-width="120" align="right"><template #default="{ row }"><span class="money">{{ row[key] ?? '待核实' }}</span></template></el-table-column>
        <el-table-column label="结果" min-width="100"><template #default="{ row }">{{ statuses[row.status] }}</template></el-table-column>
        <el-table-column prop="basis" label="核对依据" min-width="220" />
        <el-table-column prop="source" label="原件位置" min-width="160" />
      </el-table>
      <p v-if="metrics.taxes.length">计提、预缴、应补、实缴分别核对。差额＝原件金额－对应账面或凭证金额；缺少依据时不计算差额。</p>
    </div>
  </section>
</template>
<script setup>
defineProps({ version: { type: Object, required: true } })
const statements = { balance_sheet: '资产负债表', income_statement: '利润表', cash_flow_statement: '现金流量表' }
const columns = { end_amount: '期末', start_amount: '年初', period_amount: '本期', cumulative_amount: '本年累计', prior_amount: '上年' }
const historyColumns = { external_amount: '原件换算金额', saved_amount: '固定版本金额', current_amount: '当前账面金额', difference: '原件减固定版本', current_difference: '原件减当前账面' }
const assetColumns = { external_amount: '原件金额（元）', saved_amount: '固定版本（元）', current_amount: '当前账面（元）', difference: '原件减固定版本' }
const taxColumns = { external_amount: '原件金额（元）', saved_amount: '账面计提（元）', evidence_amount: '缴款证明（元）', difference: '核对差额（元）' }
const statuses = { unknown: '金额待核实', missing_basis: '依据待补', matched: '一致', mismatch: '有差异' }
</script>
<style scoped>
.evidence-comparisons p { color: var(--text-regular); line-height: 1.6; }
.evidence-comparisons :deep(.el-table) { margin: 12px 0; }
</style>
