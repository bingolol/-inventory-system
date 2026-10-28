<template>
  <el-drawer :model-value="modelValue" :title="reportTraceTitle(trace)" size="720px" :destroy-on-close="true"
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

      <p v-if="trace.formula" class="trace-formula">{{ trace.formula }}</p>

      <el-alert v-if="trace.difference?.amount" type="warning" :closable="false" class="trace-alert"
        :title="`组成项与报表差额 ${trace.difference.amount} 元：${trace.difference.reason || '保留为未解释来源'}`" />

      <section>
        <h4>组成项</h4>
        <el-table v-if="trace.components?.length" :data="trace.components" border size="small">
          <el-table-column prop="label" label="组成项" min-width="150" show-overflow-tooltip />
          <el-table-column prop="amount" label="金额" min-width="120" align="right" />
          <el-table-column prop="period" label="期间" min-width="110" />
          <el-table-column label="来源" min-width="160">
            <template #default="{ row }">
              <span>{{ sourceText(row) }}</span>
            </template>
          </el-table-column>
          <el-table-column prop="note" label="说明" min-width="130" show-overflow-tooltip />
        </el-table>
        <p v-else class="trace-muted">没有逐项组成来源；规则未建时显示“规则待补充”，不能当作 0 解释。</p>
      </section>

      <section v-if="trace.unknowns?.length">
        <h4>未知或未解释项</h4>
        <ul class="trace-list">
          <li v-for="item in trace.unknowns" :key="item.code + (item.item || '')">
            <strong>{{ item.item || item.code }}</strong>：{{ item.message }}
            <span v-if="item.amount">（{{ item.amount }} 元）</span>
          </li>
        </ul>
      </section>

      <section>
        <h4>规则依据</h4>
        <ul class="trace-list">
          <li v-for="rule in trace.rules || []" :key="rule.id">
            {{ rule.id }} · {{ rule.title }}
            <span v-if="rule.id === 'RULE-PENDING'" class="trace-muted">（规则待补充）</span>
          </li>
        </ul>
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

      <section v-if="trace.explanation_drafts?.length">
        <h4>说明草稿（{{ trace.explanation_drafts.length }}）</h4>
        <ul class="trace-list">
          <li v-for="draft in trace.explanation_drafts" :key="draft.id">
            #{{ draft.id }} {{ draft.title }}
            <span class="trace-muted">修订 {{ draft.revision }} · {{ draft.status }}</span>
          </li>
        </ul>
      </section>

      <p class="trace-footnote">下钻只读：金额取报表快照，组成项和来源回查总账；不修改账务。</p>
    </div>
  </el-drawer>
</template>

<script setup>
import { ref, watch } from 'vue'
import { getReportTrace, getReportVersionTrace } from '../api/reportFill'
import { handleError } from '../utils/errorHandler'
import {
  COLUMN_LABELS, STATUS_LABELS, displayAmount, reportTraceAmount, reportTraceTitle,
} from '../utils/reportFill'

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  params: { type: Object, default: null },
})
defineEmits(['update:modelValue'])

const trace = ref(null)
const loading = ref(false)
const error = ref('')

const columnLabel = column => COLUMN_LABELS[column] || column || '—'
const coverageLabel = status => ({ complete: '来源完整', partial: '部分来源', unknown: '来源未知' })[status] || status
const coverageType = status => ({ complete: 'success', partial: 'warning', unknown: 'info' })[status] || 'info'

function sourceText(component) {
  const sources = component.sources || []
  if (!sources.length) return '无逐笔来源'
  const first = sources[0]
  const note = first.note || first.source_type || '来源'
  return sources.length > 1 ? `${note} 等 ${sources.length} 条` : note
}

async function load() {
  if (!props.modelValue || !props.params) return
  loading.value = true
  error.value = ''
  trace.value = null
  const { statement, line, column, version_id: versionId, anchor_key: anchorKey } = props.params
  try {
    if (versionId) {
      const result = await getReportVersionTrace(versionId, { statement, line, column })
      trace.value = result
    } else {
      const result = await getReportTrace({ anchor_key: anchorKey, statement, line, column })
      trace.value = result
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
.trace-formula { margin: 12px 0; padding: 8px 12px; background: var(--el-fill-color-light); border-radius: 6px; font-size: 13px; }
.trace-alert { margin: 10px 0; }
.trace section { margin-top: 18px; }
.trace h4 { margin: 0 0 8px; }
.trace-list { margin: 0; padding-left: 20px; line-height: 1.8; }
.trace-muted { color: var(--text-placeholder); font-size: 12px; }
.trace-footnote { margin-top: 18px; color: var(--text-placeholder); font-size: 12px; }
</style>
