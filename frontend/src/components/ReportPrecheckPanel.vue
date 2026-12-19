<template>
  <section class="precheck-panel" aria-label="报表预检">
    <div class="precheck-head">
      <div>
        <strong>报表预检</strong>
        <span class="precheck-help">
          只读检查累计衔接、未分配利润跨表、年初余额和既有分类/平衡问题；刷新只更新内部校验警告，不改账。
        </span>
      </div>
      <el-button type="primary" :loading="loading" :disabled="!precheck || loading"
        @click="$emit('refresh')">刷新预检</el-button>
    </div>

    <p v-if="!precheck" class="precheck-muted">尚未读取预检结果，请先查询报表。</p>
    <template v-else>
      <p v-if="precheck.skip_reason" class="precheck-muted">{{ precheck.skip_reason }}</p>
      <template v-else>
        <p class="precheck-source" data-testid="precheck-prior-source">
          上期累计来源：{{ precheck.prior_source_label || '缺失' }}
          <template v-if="priorPeriod">（{{ priorPeriod }}）</template>
          <template v-if="missingText">；缺少期间：{{ missingText }}</template>
        </p>

        <div class="precheck-counts">
          <div v-for="item in summary" :key="item.level" class="precheck-count"
            :class="`level-${item.level}`" :data-testid="`precheck-count-${item.level}`">
            <span>{{ item.label }}</span>
            <strong>{{ counts[item.level] || 0 }}</strong>
          </div>
        </div>

        <div class="precheck-filter">
          <label><input type="checkbox" v-model="onlyIssues" />只看未通过</label>
          <span class="precheck-muted">共 {{ checks.length }} 行，当前显示 {{ visibleChecks.length }} 行</span>
        </div>
        <p class="precheck-muted">
          刷新后未通过项写入警告工作台；在警告工作台记录决定或生成说明草稿后，这里按已有决定显示级别。
        </p>

        <p v-if="!visibleChecks.length" class="precheck-muted">没有符合当前筛选的预检行。</p>
        <div v-else class="precheck-table-wrap">
          <table class="precheck-table">
            <thead>
              <tr>
                <th>级别</th><th>检查</th><th>报表</th><th>行次</th><th>项目</th>
                <th>本期</th><th>上期累计</th><th>本年累计</th><th>应有/期望</th><th>差额</th>
                <th>说明</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in visibleChecks" :key="`${item.check_code}-${item.line_code}-${item.column}`"
                :data-level="item.level" :data-line-code="item.line_code"
                :data-check-code="item.check_code">
                <td>
                  <span class="status-badge" :class="levelClass(item.level)">{{ item.level_label }}</span>
                </td>
                <td>{{ checkLabel(item.check_code) }}</td>
                <td>{{ statementShort(item.statement) }}</td>
                <td>{{ item.line_code }}</td>
                <td>{{ item.name }}</td>
                <td class="money">{{ displayAmount(item.period_amount) }}</td>
                <td class="money">{{ displayAmount(item.prior_amount) }}</td>
                <td class="money">{{ displayAmount(item.cumulative_amount) }}</td>
                <td class="money">{{ displayAmount(item.expected_value) }}</td>
                <td class="money">{{ displayAmount(item.difference) }}</td>
                <td class="precheck-message">
                  {{ item.message }}
                  <span v-if="item.sources && item.sources.length" class="precheck-sources">
                    来源：
                    <template v-for="(source, index) in item.sources" :key="`${source.line_code}-${source.column}-${index}`">
                      <span v-if="index">；</span>
                      {{ source.line_code }} {{ source.column_label }}
                      {{ displayAmount(source.amount) }}（{{ source.role }}）
                    </template>
                  </span>
                  <span v-if="item.warning_id" class="precheck-warning">已生成警告 #{{ item.warning_id }}</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>

      <section v-if="bridge" class="precheck-bridge" data-testid="income-tax-bridge">
        <h4>所得税四列桥：不同口径并列，不做直接相等校验</h4>
        <div class="precheck-table-wrap">
          <table class="precheck-table">
            <thead>
              <tr><th>口径</th><th>金额</th><th>来源</th><th>说明</th></tr>
            </thead>
            <tbody>
              <tr v-for="column in bridge.columns" :key="column.key">
                <td>{{ column.label }}</td>
                <td class="money">{{ displayAmount(column.amount) }}</td>
                <td>{{ column.source }}</td>
                <td class="precheck-message">{{ column.note }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <ul class="precheck-bridge-diffs">
          <li v-for="difference in bridge.differences" :key="difference.key">
            {{ difference.label }}：{{ displayAmount(difference.amount) }}
            <span class="precheck-muted">（{{ difference.explanation }}）</span>
          </li>
        </ul>
        <p v-for="note in bridge.notes" :key="note" class="precheck-muted">{{ note }}</p>
      </section>

      <section v-if="mismatch && mismatch.has_mismatch" class="precheck-bridge" data-testid="tax-payment-mismatch">
        <h4>申报与缴款未匹配提示：三个金额并列展示，允许暂时不一致</h4>
        <div class="precheck-table-wrap">
          <table class="precheck-table">
            <thead>
              <tr><th>口径</th><th>金额</th><th>来源</th><th>说明</th></tr>
            </thead>
            <tbody>
              <tr v-for="column in mismatch.columns" :key="column.key">
                <td>{{ column.label }}</td>
                <td class="money">{{ displayAmount(column.amount) }}</td>
                <td>{{ column.source }}</td>
                <td class="precheck-message">{{ column.note }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <ul class="precheck-bridge-diffs">
          <li v-for="difference in mismatch.differences" :key="difference.key" :data-testid="`mismatch-${difference.key}`">
            {{ difference.label }}：{{ displayAmount(difference.amount) }}
            <span class="precheck-muted">（{{ difference.explanation }}）</span>
          </li>
        </ul>
        <p v-for="note in mismatch.notes" :key="note" class="precheck-muted">{{ note }}</p>
      </section>
    </template>
  </section>
</template>

<script setup>
import { computed, ref } from 'vue'
import { displayAmount, checkLabel } from '../utils/reportFill'

const props = defineProps({
  precheck: { type: Object, default: null },
  loading: { type: Boolean, default: false },
})
defineEmits(['refresh'])

const onlyIssues = ref(true)
const summary = [
  { level: 'passed', label: '已通过' },
  { level: 'pending', label: '待确认' },
  { level: 'must_fix', label: '阻止定稿' },
  { level: 'explainable', label: '可解释差异' },
]
const statementLabels = {
  balance_sheet: '资产负债表',
  income_statement: '利润表',
  cash_flow_statement: '现金流量表',
}
const levelClasses = {
  passed: 'success',
  pending: 'warning',
  must_fix: 'danger',
  explainable: 'info',
}

const counts = computed(() => (props.precheck && props.precheck.counts) || {
  passed: 0, pending: 0, must_fix: 0, explainable: 0, total: 0,
})
const checks = computed(() => (props.precheck && props.precheck.checks) || [])
const bridge = computed(() => (props.precheck && props.precheck.income_tax_bridge) || null)
// 申报与缴款未匹配提示：有未匹配属期才显示区块（只展示不推定，不改报表数字）
const mismatch = computed(() => (props.precheck && props.precheck.tax_payment_mismatch) || null)
const visibleChecks = computed(() => (onlyIssues.value
  ? checks.value.filter(item => item.level !== 'passed')
  : checks.value))
const priorPeriod = computed(() => {
  const value = props.precheck
  if (!value || !value.prior_period_start || !value.prior_period_end) return ''
  return `${value.prior_period_start} 至 ${value.prior_period_end}`
})
const missingText = computed(() => ((props.precheck && props.precheck.missing_periods) || [])
  .map(item => `${item.label}（${item.period_start} 至 ${item.period_end}）`)
  .join('、'))

function statementShort(statement) {
  return statementLabels[statement] || statement
}
function levelClass(level) {
  return levelClasses[level] || 'info'
}
</script>

<style scoped>
.precheck-panel { padding: 4px 0; }
.precheck-head { display: flex; gap: 12px; align-items: flex-start; justify-content: space-between; flex-wrap: wrap; }
.precheck-help, .precheck-muted { color: var(--text-regular); font-size: 13px; line-height: 1.6; margin: 4px 0 8px; }
.precheck-source { font-size: 13px; line-height: 1.6; margin: 8px 0; }
.precheck-counts { display: flex; gap: 12px; flex-wrap: wrap; margin: 10px 0; }
.precheck-count { display: flex; gap: 8px; align-items: baseline; padding: 8px 14px; border-radius: 8px; border: 1px solid var(--border-lighter); background: var(--bg-card); }
.precheck-count strong { font-size: 20px; }
.precheck-count.level-must_fix strong { color: var(--danger); }
.precheck-count.level-pending strong { color: var(--warning); }
.precheck-count.level-passed strong { color: var(--success); }
.precheck-filter { display: flex; gap: 16px; align-items: center; font-size: 13px; margin: 8px 0; flex-wrap: wrap; }
.precheck-table-wrap { overflow-x: auto; }
.precheck-table { width: 100%; border-collapse: collapse; font-size: 13px; }
.precheck-table th, .precheck-table td { border-bottom: 1px solid var(--border-lighter); padding: 8px; text-align: left; vertical-align: top; }
.precheck-table th { white-space: nowrap; color: var(--text-regular); font-weight: 600; }
@media (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .precheck-table .status-badge { white-space: nowrap; }
}
.precheck-table .money { text-align: right; white-space: nowrap; }
.precheck-message { min-width: 280px; line-height: 1.6; }
.precheck-warning { display: block; color: var(--primary); font-size: 12px; }
.precheck-sources { display: block; color: var(--text-placeholder); font-size: 12px; }
.precheck-bridge { margin-top: 18px; padding-top: 12px; border-top: 1px solid var(--border-lighter); }
.precheck-bridge h4 { margin: 0 0 8px; }
.precheck-bridge-diffs { margin: 8px 0; padding-left: 20px; line-height: 1.8; }
</style>
