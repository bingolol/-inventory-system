<template>
  <el-drawer :model-value="modelValue" :title="reportTraceTitle(trace)" size="760px" :destroy-on-close="true"
    @update:model-value="$emit('update:modelValue', $event)">
    <div v-if="loading" class="trace-loading">正在读取来源…</div>
    <el-alert v-else-if="error" :title="error" type="error" :closable="false" />
    <div v-else-if="trace" class="trace" data-testid="report-trace-drawer">
      <div class="trace-head">
        <div>
          <h3>{{ trace.line?.label || trace.line?.code }}</h3>
          <p class="trace-meta">
            {{ trace.line?.code }} · {{ columnLabel(trace.column) }} · {{ trace.period }} ·
            单位：{{ trace.unit }}
          </p>
        </div>
        <div class="trace-amount">
          <strong>{{ reportTraceAmount(trace) }}</strong>
          <span class="status-badge" :class="coverageType(trace.coverage_status)">
            {{ coverageLabel(trace.coverage_status) }}
          </span>
        </div>
      </div>

      <div class="trace-summary" data-testid="trace-summary">
        <p><span class="trace-label">来源摘要：</span>{{ sourceSummary }}</p>
        <p><span class="trace-label">来源完整度：</span>{{ coverageLabel(trace.coverage_status) }}</p>
        <p data-testid="trace-comparison-summary">
          <span class="trace-label">变化摘要：</span>{{ comparisonSummary }}
        </p>
      </div>

      <div class="trace-actions">
        <el-button type="primary" size="small" :loading="copying" data-testid="trace-copy-draft"
          @click="copyToDraft">复制到说明草稿</el-button>
        <span class="trace-muted">
          保存后到「报表填报 → 说明草稿」确认；确认不改账，也不代表税务页面已接受。
        </span>
      </div>

      <el-collapse v-model="expandedPanels" class="trace-detail" @change="onDetailChange">
        <el-collapse-item name="detail" :title="`金额构成与解释（组成项 ${trace.components?.length || 0} 项）`">
          <p class="trace-unexplained" data-testid="trace-unexplained">
            未解释余额：{{ unexplainedText }}
          </p>
          <p v-if="trace.formula" class="trace-formula">{{ trace.formula }}</p>
          <el-alert v-if="trace.difference?.amount" type="warning" :closable="false" class="trace-alert"
            :title="`组成项与报表差额 ${trace.difference.amount} 元：${trace.difference.reason || '保留为未解释来源'}`" />

          <section v-if="invoiceGroups.length" data-testid="trace-invoice-list">
            <h4>发票清单（{{ invoiceRowCount }} 张）</h4>
            <el-table v-for="(group, groupIndex) in invoiceGroups" :key="groupIndex"
              :data="group.rows" border size="small">
              <el-table-column v-for="column in group.columns" :key="column.key"
                :prop="column.key" :label="column.label" show-overflow-tooltip
                :min-width="column.key === 'item_note' ? 180 : 120" />
            </el-table>
            <p class="trace-muted">票面事实按后端下钻原样列出，前端不加总、不改写。</p>
          </section>

          <section>
            <h4>组成项</h4>
            <el-table v-if="trace.components?.length" :data="trace.components" border size="small"
              @expand-change="onComponentExpand">
              <el-table-column type="expand">
                <template #default="{ row }">
                  <div class="component-detail" data-testid="trace-component-detail">
                    <p class="trace-muted">
                      科目：{{ row.account_code || '无科目（流水/业务事实）' }} ·
                      期间：{{ row.period || '—' }}
                    </p>
                    <p v-if="!(row.rule_ids || []).length" class="trace-gap" data-testid="component-rule-gap">
                      规则待补充：{{ row.gap_reason || '知识库没有该科目的生效规则' }}
                    </p>
                    <ReportRuleDetail v-for="rule in componentRules(row)" :key="rule.id"
                      :rule="rule" :judgement="rule.case_judgement"
                      :detail="ruleDetails[rule.id]" :loading="!!ruleLoading[rule.id]" />
                    <p class="component-tax" data-testid="component-tax">
                      税务口径：{{ componentTaxText(row, trace) }}
                    </p>
                    <div class="component-sources">
                      <h5>来源（{{ row.sources?.length || 0 }}）</h5>
                      <ul v-if="row.sources?.length" class="trace-list">
                        <li v-for="(source, index) in row.sources" :key="`${source.source_type}-${source.source_id}-${index}`">
                          {{ sourceLinkText(source) }}
                        </li>
                      </ul>
                      <p v-else class="trace-muted">无逐笔来源。</p>
                    </div>
                  </div>
                </template>
              </el-table-column>
              <el-table-column prop="label" label="组成项" min-width="150" show-overflow-tooltip />
              <el-table-column prop="amount" label="金额" min-width="110" align="right" />
              <el-table-column prop="period" label="期间" min-width="100" />
              <el-table-column label="来源" min-width="150">
                <template #default="{ row }">
                  <span>{{ sourceText(row) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="规则" min-width="120">
                <template #default="{ row }">
                  <span v-if="(row.rule_ids || []).length">{{ row.rule_ids.join('、') }}</span>
                  <span v-else class="trace-gap">规则待补充</span>
                </template>
              </el-table-column>
            </el-table>
            <p v-else class="trace-muted">没有逐项组成来源；规则未建时显示“规则待补充”，不能当作 0 解释。</p>
          </section>

          <section data-testid="trace-unknowns">
            <h4>未知或未解释项（{{ trace.unknowns?.length || 0 }}）</h4>
            <ul v-if="trace.unknowns?.length" class="trace-list">
              <li v-for="item in trace.unknowns" :key="item.code + (item.item || '')">
                <strong>{{ item.item || item.code }}</strong>：{{ item.message }}
                <span v-if="item.amount">（{{ item.amount }} 元）</span>
              </li>
            </ul>
            <p v-else class="trace-muted">没有未知项记录；未解释余额仍单列在上方。</p>
          </section>

          <section data-testid="trace-row-source-links">
            <h4>行级来源链接（{{ trace.source_links?.length || 0 }}）</h4>
            <ul v-if="trace.source_links?.length" class="trace-list">
              <li v-for="(link, index) in trace.source_links" :key="`${link.source_type}-${link.source_id}-${index}`">
                {{ sourceLinkText(link) }}
              </li>
            </ul>
            <p v-else class="trace-muted">没有行级来源链接；不把空白当作已核对。</p>
          </section>

          <section v-if="caseJudgements.length" data-testid="trace-case-judgements">
            <h4>本例判断</h4>
            <ul class="trace-list">
              <li v-for="item in caseJudgements" :key="item.rule_id">
                <strong>{{ item.rule_id }}</strong>：
                <span v-if="item.status === 'applicable'">
                  已按可计算事实核对，依据与事实见下方规则详情。
                </span>
                <span v-else class="trace-gap">需人工判断：{{ item.basis }}</span>
              </li>
            </ul>
          </section>

          <section>
            <h4>本行规则依据</h4>
            <ReportRuleDetail v-for="rule in trace.rules || []" :key="rule.id"
              :rule="rule" :judgement="rule.case_judgement"
              :detail="ruleDetails[rule.id]" :loading="!!ruleLoading[rule.id]" />
          </section>

          <section v-if="trace.baseline_diff">
            <h4>历史基准差异</h4>
            <p class="trace-muted">
              基准决定 #{{ trace.baseline_diff.baseline_decision_id }}：
              {{ trace.baseline_diff.reason || '保留历史基准差异' }}
            </p>
          </section>

          <section v-if="trace.warnings?.length">
            <h4>关联警告（{{ trace.warnings.length }}）</h4>
            <ul class="trace-list">
              <li v-for="warning in trace.warnings" :key="warning.id">
                <span class="status-badge" :class="warning.status === 'open' ? 'danger' : 'info'">
                  {{ STATUS_LABELS[warning.status] || warning.status }}
                </span>
                {{ warning.source_text || warning.field_label }}
                <span class="trace-muted">
                  当前 {{ displayAmount(warning.current_value) }} / 期望 {{ displayAmount(warning.expected_value) }}
                </span>
              </li>
            </ul>
          </section>

          <section>
            <h4>说明草稿（{{ trace.explanation_drafts?.length || 0 }}）</h4>
            <ul v-if="trace.explanation_drafts?.length" class="trace-list">
              <li v-for="draft in trace.explanation_drafts" :key="draft.id">
                #{{ draft.id }} {{ draft.title }}
                <span class="trace-muted">修订 {{ draft.revision }} · {{ draft.status }}</span>
              </li>
            </ul>
            <p v-else class="trace-muted">暂无说明草稿；可点“复制到说明草稿”为当前数字生成草稿。</p>
          </section>
        </el-collapse-item>

        <el-collapse-item name="comparison" :title="comparisonTitle">
          <div v-if="comparison && comparison.available" data-testid="trace-comparison">
            <p class="trace-unexplained" data-testid="trace-comparison-amounts">
              {{ comparison.current_label }}：{{ displayAmount(comparison.current_amount) }}
              · {{ comparison.prior_label }}：{{ displayAmount(comparison.prior_amount) }}
              · 变化：{{ displayAmount(comparison.change_amount) }}（金额单位：元）
            </p>
            <p class="trace-muted" data-testid="trace-comparison-source">
              对比口径：{{ comparison.basis_label || '对比' }}
              <template v-if="comparison.prior_source_label">
                · {{ comparison.prior_label }}来源：{{ comparison.prior_source_label }}
              </template>
              <template v-if="comparison.prior_period"> · {{ comparison.prior_label }} {{ comparison.prior_period }}</template>
            </p>
            <p v-if="comparison.note" class="trace-muted">{{ comparison.note }}</p>

            <p v-if="comparison.attribution_status === 'pending'" class="trace-gap"
              data-testid="trace-comparison-pending">
              {{ comparison.attribution_note }}
            </p>
            <div v-else data-testid="trace-comparison-changes">
              <h5>组成项变化（{{ comparison.component_changes?.length || 0 }}）</h5>
              <table class="trace-compare-table">
                <thead>
                  <tr><th>组成项</th><th>本期/期末</th><th>上期/年初</th><th>变化</th></tr>
                </thead>
                <tbody>
                  <tr v-for="item in comparison.component_changes" :key="`${item.account_code}-${item.label}`">
                    <td>
                      {{ item.label }}
                      <span v-if="item.account_code" class="trace-muted">（{{ item.account_code }}）</span>
                    </td>
                    <td class="num">{{ displayAmount(item.current_amount) }}</td>
                    <td class="num">{{ displayAmount(item.prior_amount) }}</td>
                    <td class="num">{{ displayAmount(item.change_amount) }}</td>
                  </tr>
                </tbody>
              </table>
              <p v-if="comparison.unexplained_change !== null && comparison.unexplained_change !== undefined"
                class="trace-unexplained" data-testid="trace-comparison-unexplained">
                未解释变化：{{ comparison.unexplained_change }} 元（单列，不自动凑平）
              </p>
              <p v-if="comparison.attribution_note" class="trace-muted">{{ comparison.attribution_note }}</p>
            </div>

            <section v-if="comparison.historical?.length" data-testid="trace-comparison-historical">
              <h5>历史报表原件三列对照（{{ comparison.historical.length }}）</h5>
              <table class="trace-compare-table">
                <thead>
                  <tr><th>行次</th><th>external 原件</th><th>saved 保存版本</th><th>current 当前账面</th><th>差额</th></tr>
                </thead>
                <tbody>
                  <tr v-for="item in comparison.historical"
                    :key="`${item.evidence_id}-${item.line_no}-${item.column}`">
                    <td>#{{ item.evidence_id }} 第{{ item.line_no }}行 {{ COLUMN_LABELS[item.column] || item.column }}</td>
                    <td class="num">{{ displayAmount(item.external_amount) }}</td>
                    <td class="num">{{ displayAmount(item.saved_amount) }}</td>
                    <td class="num">{{ displayAmount(item.current_amount) }}</td>
                    <td class="num">{{ displayAmount(item.difference) }}</td>
                  </tr>
                </tbody>
              </table>
              <p class="trace-gap" data-testid="trace-comparison-historical-note">
                {{ comparison.historical_note }}
              </p>
            </section>
            <p class="trace-muted">
              可点上方“复制到说明草稿”，变化解释会一并写入草稿；确认不改账，也不代表税务页面已接受。
            </p>
          </div>
          <p v-else class="trace-muted" data-testid="trace-comparison-unavailable">
            {{ comparison?.reason || '变化解释待补充' }}
          </p>
        </el-collapse-item>
      </el-collapse>

      <p class="trace-footnote">下钻只读：金额取报表快照，组成项和来源回查总账；不修改账务。规则正文按 rule_id 实时读取，不复制到本页。</p>
    </div>
  </el-drawer>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { getKnowledgeRule } from '../api/knowledge'
import { useAccountStore } from '../stores/account'
import { useEnumsStore } from '../stores/enums'
import {
  createReportExplanation, getReportTrace, getReportVersionTrace,
} from '../api/reportFill'
import { handleError } from '../utils/errorHandler'
import {
  COLUMN_LABELS, STATUS_LABELS, buildTraceDraftPayload,
  componentTaxText, displayAmount, invoiceTraceGroups, reportTraceAmount, reportTraceTitle,
  sourceRefDisplay, sourceRefLabel, traceComparisonSummary, traceSourceSummary,
  unexplainedBalanceText,
} from '../utils/reportFill'
import ReportRuleDetail from './ReportRuleDetail.vue'

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  params: { type: Object, default: null },
})
const emit = defineEmits(['update:modelValue', 'saved'])

const accountStore = useAccountStore()
// 来源类型标签与填报页下拉同源，都取 /api/enums 的 source_ref_types（#212）
const enumsStore = useEnumsStore()
enumsStore.fetchEnums()
const trace = ref(null)
const loading = ref(false)
const error = ref('')
const copying = ref(false)
const expandedPanels = ref([])
const ruleDetails = ref({})
const ruleLoading = ref({})

const columnLabel = column => COLUMN_LABELS[column] || column || '—'
const coverageLabel = status => ({ complete: '来源完整', partial: '部分来源', unknown: '来源未知' })[status] || status
const coverageType = status => ({ complete: 'success', partial: 'warning', unknown: 'info' })[status] || 'info'
const sourceSummary = computed(() => traceSourceSummary(trace.value, enumsStore.enums))
const invoiceGroups = computed(() => invoiceTraceGroups(trace.value, enumsStore.enums))
const invoiceRowCount = computed(() => invoiceGroups.value.reduce(
  (total, group) => total + group.rows.length, 0))
const unexplainedText = computed(() => unexplainedBalanceText(trace.value))
const comparison = computed(() => trace.value?.comparison || null)
const caseJudgements = computed(() => (trace.value?.rules || [])
  .map(rule => rule.case_judgement)
  .filter(Boolean))
const comparisonSummary = computed(() => traceComparisonSummary(trace.value))
const comparisonTitle = computed(() => {
  const value = comparison.value
  if (!value) return '变化解释（待补充）'
  if (value.available === false) return '变化解释（不适用）'
  return `变化解释（${value.basis_label || '对比'}）`
})
const periodEnd = computed(() => {
  const period = String(trace.value?.period || '')
  return period.includes('~') ? period.split('~')[1] : ''
})

function sourceText(component) {
  const sources = component.sources || []
  if (!sources.length) return '无逐笔来源'
  const first = sources[0]
  const note = first.note || sourceRefLabel(first.source_type, enumsStore.enums)
  return sources.length > 1 ? `${note} 等 ${sources.length} 条` : note
}

function sourceLinkText(link) {
  if (!link) return ''
  const display = sourceRefDisplay(link)
  return [
    sourceRefLabel(link.source_type, enumsStore.enums),
    display.text,
    link.amount ? `金额 ${link.amount}` : '',
    display.gap || !link.period ? '' : `（${link.period}）`,
  ].filter(Boolean).join(' · ')
}

function componentRules(row) {
  return (row.rule_ids || []).map(id => {
    const rule = (trace.value?.rules || []).find(item => item.id === id)
    return rule || { id, title: '规则待补充', status: 'missing', gap_reason: row.gap_reason || '' }
  })
}

function knowledgeParams() {
  const params = {}
  if (periodEnd.value) params.as_of = periodEnd.value
  const accountId = Number(accountStore.currentAccountId || 0)
  if (Number.isInteger(accountId) && accountId > 0) params.account_id = accountId
  return params
}

async function ensureRuleDetails(ids) {
  const wanted = [...new Set((ids || []).filter(id => id && id !== 'RULE-PENDING'))]
  const pending = wanted.filter(id => !(id in ruleDetails.value) && !ruleLoading.value[id])
  if (!pending.length) return
  await Promise.all(pending.map(async id => {
    ruleLoading.value = { ...ruleLoading.value, [id]: true }
    try {
      const detail = await getKnowledgeRule(id, knowledgeParams())
      ruleDetails.value = { ...ruleDetails.value, [id]: detail }
    } catch (err) {
      ruleDetails.value = {
        ...ruleDetails.value,
        [id]: {
          status: 'missing', title: '规则待补充',
          gap_reason: handleError(err, {
            defaultMsg: '知识库没有该规则编号或目标期末生效版本',
            feedback: 'silent',
          }).message,
        },
      }
    } finally {
      ruleLoading.value = { ...ruleLoading.value, [id]: false }
    }
  }))
}

function onDetailChange(names) {
  if ((names || []).includes('detail')) {
    ensureRuleDetails((trace.value?.rules || []).map(rule => rule.id))
  }
}

function onComponentExpand(row, expandedRows) {
  const expanded = Array.isArray(expandedRows) ? expandedRows.includes(row) : !!expandedRows
  if (expanded) ensureRuleDetails(row.rule_ids || [])
}

async function copyToDraft() {
  if (!trace.value) return
  copying.value = true
  try {
    const payload = buildTraceDraftPayload(trace.value, { enums: enumsStore.enums })
    const created = await createReportExplanation(payload)
    ElMessage.success(`说明草稿已保存（#${created.id}，未确认）；请到「说明草稿」页确认`)
    emit('saved', created)
    await load()
  } catch (err) {
    handleError(err, { defaultMsg: '保存说明草稿失败' })
  } finally {
    copying.value = false
  }
}

async function load() {
  if (!props.modelValue || !props.params) return
  loading.value = true
  error.value = ''
  trace.value = null
  expandedPanels.value = []
  ruleDetails.value = {}
  ruleLoading.value = {}
  const { statement, line, column, version_id: versionId, anchor_key: anchorKey,
    warning_id: warningId } = props.params
  try {
    if (versionId) {
      trace.value = await getReportVersionTrace(versionId, { statement, line, column, warning_id: warningId })
    } else {
      trace.value = await getReportTrace({
        anchor_key: anchorKey, statement, line, column, warning_id: warningId,
      })
    }
  } catch (err) {
    error.value = handleError(err, { defaultMsg: '读取数字下钻失败' }).message
  } finally {
    loading.value = false
  }
}

watch(() => [props.modelValue, props.params], load, { immediate: true, deep: true })
</script>

<style scoped>
.trace-loading { padding: 24px; color: var(--text-placeholder); }
.trace-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; }
.trace-head h3 { margin: 0 0 4px; }
.trace-meta { margin: 0; color: var(--text-placeholder); font-size: 12px; }
.trace-amount { text-align: right; }
.trace-amount strong { display: block; font-size: 24px; font-variant-numeric: tabular-nums; }
.trace-summary { margin: 12px 0; padding: 8px 12px; border-radius: 6px; background: var(--el-fill-color-light); }
.trace-summary p { margin: 2px 0; font-size: 13px; }
.trace-label { color: var(--text-placeholder); }
.trace-actions { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 10px; }
.trace-detail { margin-top: 8px; }
.trace-unexplained { margin: 4px 0; font-weight: 600; }
.trace-formula { margin: 12px 0; padding: 8px 12px; background: var(--el-fill-color-light); border-radius: 6px; font-size: 13px; }
.trace-alert { margin: 10px 0; }
.trace section { margin-top: 18px; }
.trace h4 { margin: 0 0 8px; }
.trace h5 { margin: 8px 0 4px; font-size: 13px; }
.trace-list { margin: 0; padding-left: 20px; line-height: 1.8; }
.trace-muted { color: var(--text-placeholder); font-size: 12px; }
.trace-gap { color: var(--el-color-warning-dark-2); font-size: 12px; }
.component-detail { padding: 6px 2px; }
.component-tax { font-size: 13px; }
.trace-compare-table { width: 100%; border-collapse: collapse; font-size: 13px; }
.trace-compare-table th, .trace-compare-table td {
  padding: 6px 8px; border-bottom: 1px solid var(--el-border-color-lighter); text-align: left;
}
.trace-compare-table .num { text-align: right; font-variant-numeric: tabular-nums; }
.trace-footnote { margin-top: 18px; color: var(--text-placeholder); font-size: 12px; }
</style>
