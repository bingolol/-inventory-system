<template>
  <el-drawer :model-value="modelValue" :title="reportTraceTitle(trace)" size="min(760px, 100vw)"
    class="report-trace-drawer" :destroy-on-close="true" @update:model-value="$emit('update:modelValue', $event)">
    <template #header="{ titleId }">
      <div class="trace-title">
        <p>{{ trace?.synthetic_warning ? '内部校验' : trace?.statement_label || '报表来源' }}<template v-if="trace?.line?.row"> · 第{{ trace.line.row }}行</template></p>
        <h2 :id="titleId">{{ trace?.line?.label || trace?.line?.code || '数字下钻' }}<template v-if="trace?.column"> · {{ columnLabel(trace.column) }}</template></h2>
      </div>
    </template>
    <div v-if="loading" class="trace-loading">正在读取来源…</div>
    <el-alert v-else-if="error" :title="error" type="error" :closable="false" />
    <div v-else-if="trace" class="trace" data-testid="report-trace-drawer">
      <div class="trace-head" data-testid="trace-at-a-glance">
        <div class="trace-amount">
          <span class="trace-label">报表金额<span v-if="trace.unit">（{{ trace.unit }}）</span></span>
          <strong>{{ reportTraceAmount(trace) }}</strong>
        </div>
        <div class="trace-reconciliation">
          <p data-testid="trace-report-period"><span class="trace-label">报表区间</span> <span>{{ reportPeriod }}</span></p>
          <p data-testid="trace-unexplained"><span class="trace-label">金额核对</span> <strong>{{ amountReconciliation }}</strong></p>
          <p v-if="ruleReviewNeeded" data-testid="trace-rule-review" class="trace-gap">规则有待核对</p>
        </div>
      </div>

      <el-alert v-if="hasDifference" type="warning" :closable="false" class="trace-alert"
        data-testid="trace-amount-difference"
        :title="`本行有 ${trace.difference.amount} 元差额`">
        <p>{{ trace.difference.reason || '这部分没有组成项解释。' }}</p>
      </el-alert>

      <div class="trace-summary" data-testid="trace-summary">
        <p><span class="trace-label">来源摘要</span><span>{{ sourceSummary }}</span></p>
        <p data-testid="trace-comparison-summary"><span class="trace-label">变化摘要</span><span>{{ comparisonSummary }}</span></p>
      </div>

      <el-collapse v-model="expandedPanels" class="trace-detail" @change="onDetailChange">
        <el-collapse-item name="detail" :title="`金额构成与解释（组成项 ${trace.components?.length || 0} 项）`">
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
            <p class="trace-muted trace-component-help">展开某项可核对所用规则和原凭证。来源期间按该组成项的取数口径显示，可能与报表区间不同。</p>
            <el-table v-if="trace.components?.length" :data="trace.components" border size="small"
              @expand-change="onComponentExpand">
              <el-table-column type="expand">
                <template #default="{ row }">
                  <div class="component-detail" data-testid="trace-component-detail">
                    <div class="component-overview">
                      <p><span class="trace-label">科目</span> {{ row.account_code || '无科目（流水/业务事实）' }}</p>
                      <p data-testid="component-source-period"><span class="trace-label">来源期间</span> {{ row.period || '—' }}</p>
                    </div>
                    <p v-if="!(row.rule_ids || []).length" class="trace-gap" data-testid="component-rule-gap">
                      <strong>规则待补充：</strong>{{ row.gap_reason || '知识库没有该科目的生效规则' }}
                    </p>
                    <ReportRuleDetail v-for="rule in componentRules(row)" :key="rule.id"
                      :rule="rule" :judgement="rule.case_judgement"
                      :detail="ruleDetails[rule.id]" :loading="!!ruleLoading[rule.id]" />
                    <p class="component-tax" data-testid="component-tax">
                      <strong>税务口径：</strong>{{ componentTaxText(row, trace) }}
                    </p>
                    <div class="component-sources" data-testid="component-trace-sources">
                      <h5>逐条来源（{{ row.sources?.length || 0 }} 条）</h5>
                      <ReportTraceSources :sources="row.sources || []" :enums="enumsStore.enums" />
                    </div>
                  </div>
                </template>
              </el-table-column>
              <el-table-column prop="label" label="组成项" min-width="150" show-overflow-tooltip />
              <el-table-column prop="amount" label="金额" min-width="91" align="right" />
              <el-table-column prop="period" label="来源期间" min-width="124" show-overflow-tooltip />
              <el-table-column label="来源" min-width="110">
                <template #default="{ row }">
                  <span>{{ sourceText(row) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="规则" min-width="94">
                <template #default="{ row }">
                  <span v-if="(row.rule_ids || []).length">{{ row.rule_ids.join('、') }}</span>
                  <span v-else class="trace-gap">规则待补充</span>
                </template>
              </el-table-column>
            </el-table>
            <p v-else class="trace-muted">没有逐项组成来源；规则未建时显示“规则待补充”，不能当作 0 解释。</p>
          </section>

          <p v-if="trace.formula" class="trace-formula"><span class="trace-label">取数式</span> {{ trace.formula }}</p>

          <section data-testid="trace-unknowns">
            <h4>未知或未解释项（{{ trace.unknowns?.length || 0 }}）</h4>
            <ul v-if="trace.unknowns?.length" class="trace-list">
              <li v-for="item in trace.unknowns" :key="item.code + (item.item || '')">
                <strong>{{ item.item || item.code }}</strong>：{{ item.message }}
                <span v-if="item.amount">（{{ item.amount }} 元）</span>
              </li>
            </ul>
            <p v-else class="trace-muted">没有额外的未知项；金额核对状态已在上面列出。</p>
          </section>

          <section v-if="trace.source_links?.length" data-testid="trace-row-source-links">
            <h4>本行补充来源（{{ trace.source_links.length }} 条）</h4>
            <ReportTraceSources :sources="trace.source_links" :enums="enumsStore.enums" />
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
              可点下方“复制到说明草稿”，变化解释会一并写入草稿；确认不改账，也不代表税务页面已接受。
            </p>
          </div>
          <p v-else class="trace-muted" data-testid="trace-comparison-unavailable">
            {{ comparison?.reason || '变化解释待补充' }}
          </p>
        </el-collapse-item>
      </el-collapse>

      <div class="trace-actions" data-testid="trace-draft-action">
        <div>
          <strong>要留下核对说明？</strong>
          <p class="trace-muted">只保存本地草稿，可到「报表填报 → 说明草稿」核对与确认。不改账，也不会报送税务。</p>
        </div>
        <el-button plain type="primary" :loading="copying" data-testid="trace-copy-draft"
          @click="copyToDraft">复制到说明草稿</el-button>
      </div>
      <p class="trace-footnote">报表金额取自快照；组成项和来源回查总账，规则依据按期末日期读取。</p>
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
  sourceRefLabel, traceComparisonSummary, traceSourceSummary,
} from '../utils/reportFill'
import ReportRuleDetail from './ReportRuleDetail.vue'
import ReportTraceSources from './ReportTraceSources.vue'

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
const sourceSummary = computed(() => traceSourceSummary(trace.value, enumsStore.enums))
const invoiceGroups = computed(() => invoiceTraceGroups(trace.value, enumsStore.enums))
const invoiceRowCount = computed(() => invoiceGroups.value.reduce(
  (total, group) => total + group.rows.length, 0))
const reportPeriod = computed(() => trace.value?.period?.replace('~', ' 至 ') || '—')
const hasDifference = computed(() => {
  const amount = trace.value?.difference?.amount
  return amount != null && String(amount).trim() !== '' && Number.isFinite(Number(amount)) && Number(amount) !== 0
})
const amountReconciliation = computed(() => {
  const row = trace.value
  if (!row || row.coverage_status === 'unknown' || row.unexplained_balance == null
    || String(row.unexplained_balance).trim() === '' || !row.components?.length) {
    return '来源待核对'
  }
  if (Number(row.unexplained_balance) === 0) return '组成项已对上'
  return '有未解释差额'
})
const ruleReviewNeeded = computed(() => (
  (trace.value?.components || []).some(row => !(row.rule_ids || []).length || !!row.gap_reason)
  || (trace.value?.rules || []).some(rule => rule.status === 'missing' || !!rule.gap_reason)
))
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
:global(.report-trace-drawer .el-drawer__header) {
  align-items: center; gap: 12px; margin: 0; padding: 14px 19px 11px;
  border-bottom: 1px solid var(--el-border-color-light);
}
:global(.report-trace-drawer .el-drawer__body) { padding: 15px 19px 18px; }
.trace-title { min-width: 0; color: var(--el-text-color-primary); }
.trace-title p { margin: 0 0 3px; font-size: 12px; color: var(--el-text-color-secondary); }
.trace-title h2 { margin: 0; font-size: 19px; line-height: 1.35; overflow-wrap: anywhere; }
.trace-loading { padding: 24px; color: var(--el-text-color-secondary); }
.trace-head {
  display: grid; grid-template-columns: minmax(160px, 1fr) minmax(220px, 1fr);
  align-items: center; gap: 12px 18px; padding: 12px 15px;
  border: 1px solid var(--el-border-color-light); border-radius: 8px;
  background: var(--el-fill-color-light);
}
.trace-amount strong { display: block; font-size: clamp(23px, 3vw, 31px); line-height: 1.3; font-variant-numeric: tabular-nums; }
.trace-reconciliation { min-width: 0; }
.trace-reconciliation p { margin: 0; font-size: 13px; line-height: 1.6; }
.trace-reconciliation p + p { margin-top: 3px; }
.trace-summary { margin: 10px 0; padding: 7px 2px; }
.trace-summary p { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: 0 9px; margin: 3px 0; font-size: 13px; line-height: 1.45; }
.trace-label { color: var(--el-text-color-secondary); font-size: 12px; font-weight: 500; margin-right: 5px; }
.trace-actions {
  display: flex; align-items: center; justify-content: space-between; gap: 8px 12px; flex-wrap: wrap;
  margin: 14px 0 0; padding: 11px 12px; border: 1px solid var(--el-border-color-light);
  border-radius: 7px; font-size: 13px;
}
.trace-actions p { margin: 2px 0 0; }
.trace-detail { margin-top: 8px; }
.trace-detail :deep(.el-collapse-item__header) { font-weight: 600; line-height: 1.4; min-height: 43px; height: auto; padding: 8px 4px; }
.trace-unexplained { margin: 4px 0; font-weight: 600; }
.trace-formula { margin: 9px 0; font-size: 12px; overflow-wrap: anywhere; }
.trace-alert { margin: 8px 0; }
.trace-alert p { margin: 0; }
.trace section { margin-top: 12px; }
.trace h4 { margin: 0 0 5px; font-size: 14px; }
.trace h5 { margin: 6px 0 3px; font-size: 13px; }
.trace-list { margin: 0; padding-left: 20px; line-height: 1.65; }
.trace-muted { color: var(--el-text-color-secondary); font-size: 12px; }
.trace-gap { color: var(--warning); font-size: 12px; }
.trace-component-help { margin: 0 0 7px; }
.component-detail { padding: 8px 9px 9px; background: var(--el-fill-color-lighter); }
.component-overview { display: flex; flex-wrap: wrap; gap: 3px 16px; }
.component-overview p, .component-detail > p { margin: 3px 0; font-size: 13px; line-height: 1.45; }
.component-tax { color: var(--el-text-color-regular); }
.component-sources { margin-top: 7px; }
@media (max-width: 600px) {
  :global(.report-trace-drawer .el-drawer__header),
  :global(.report-trace-drawer .el-drawer__body) { padding-left: 12px; padding-right: 12px; }
  .trace-head { grid-template-columns: 1fr; gap: 5px; }
}
.trace-compare-table { width: 100%; border-collapse: collapse; font-size: 13px; }
.trace-compare-table th, .trace-compare-table td {
  padding: 6px 8px; border-bottom: 1px solid var(--el-border-color-lighter); text-align: left;
}
.trace-compare-table .num { text-align: right; font-variant-numeric: tabular-nums; }
.trace-footnote { margin-top: 18px; color: var(--text-placeholder); font-size: 12px; }
</style>
