<template>
  <div v-if="summary && checks.length" class="rc" data-testid="reconciliation-checks">
    <div class="rc-head">
      <span class="rc-title">核对结果</span>
      <span v-if="observation" class="rc-trial" data-testid="observation-trial-run">
        {{ observation.state_label || '试运行' }}（观察期规则只报告，不阻断月结）
      </span>
      <span class="rc-sub">{{ summary.scope }}</span>
    </div>
    <div v-if="observation" class="rc-observation" data-testid="observation-note">{{ observation.note }}</div>
    <div v-if="observation && observation.scope_note" class="rc-meta" data-testid="observation-scope">
      {{ observation.scope_note }}
    </div>
    <ul v-if="observationRules.length" class="rc-rules" data-testid="observation-rules">
      <li v-for="rule in observationRules" :key="rule.key">
        {{ rule.label }}：{{ rule.observation_label }}（只报告，不显示全量通过）
      </li>
    </ul>
    <div class="rc-rows">
      <div v-for="row in checks" :key="row.key" class="rc-row" :data-testid="`check-row-${row.key}`">
        <div class="rc-row-head">
          <span class="rc-label">{{ row.label }}</span>
          <span class="rc-state" :class="stateClass(row)">{{ stateText(row) }}</span>
          <span v-if="row.trial_run" class="rc-trial-inline" data-testid="row-trial-run">试运行·只报告</span>
          <el-button v-if="row.route" link type="primary" size="small" @click="go(row.route)">
            {{ row.route_label || '去查看' }}
          </el-button>
        </div>

        <template v-if="row.key === 'balance_sheet_equation'">
          <div class="rc-note">{{ row.boundary || row.note }}</div>
        </template>

        <template v-else-if="row.key === 'business_reconciliation'">
          <div class="rc-note">{{ row.note }}</div>
          <div class="rc-meta">覆盖范围：{{ coverageText(row) }}</div>
          <ul v-if="skippedOf(row).length" class="rc-skips" data-testid="business-skip-reasons">
            <li v-for="(skip, index) in skippedOf(row)" :key="index">
              {{ skipPrefix(skip) }}{{ skip.object }}：{{ skip.reason }}
            </li>
          </ul>
          <div class="rc-meta">{{ verificationNote(row) }}</div>
          <div v-if="confirmedErrors(row).length || pendingClassification(row).length" data-testid="business-items">
            <div v-if="confirmedErrors(row).length" data-testid="confirmed-errors">
              <div class="rc-items-title">已证实账务错误（{{ confirmedErrors(row).length }}）</div>
              <ul class="rc-items">
                <li v-for="(item, index) in confirmedErrors(row)" :key="item.key || index" class="rc-item">
                  <div class="rc-item-head">
                    <span class="rc-item-tag bad">有差异</span>
                    <span v-if="item.blocking_condition_label" class="rc-item-tag cond">
                      {{ item.blocking_condition_label }}
                    </span>
                    <span class="rc-item-title">{{ item.category_label || item.category }}</span>
                    <span v-if="item.root_cause_label" class="rc-item-cause">{{ item.root_cause_label }}</span>
                    <el-button v-if="item.source_document && item.source_document.route" link type="primary" size="small"
                      @click="go(item.source_document.route)">
                      {{ item.source_document.route_label || item.source_document.no || '查看原单' }}
                    </el-button>
                    <span v-else class="rc-gap" data-testid="item-source-gap">{{ sourceGapText(item) }}</span>
                  </div>
                  <div class="rc-item-values">{{ valuesText(item) }}</div>
                  <div v-if="item.basis" class="rc-item-basis">{{ item.basis }}</div>
                  <div v-if="entriesOf(item).length" class="rc-item-links">
                    <el-button v-for="(entry, entryIndex) in entriesOf(item)" :key="entryIndex"
                      link type="primary" size="small" @click="go(entry.route)">{{ entry.label }}</el-button>
                  </div>
                </li>
              </ul>
            </div>
            <div v-if="pendingClassification(row).length" data-testid="pending-classification">
              <div class="rc-items-title">
                分类待确认（{{ pendingClassification(row).length }}）——不计入已证实错误
              </div>
              <ul class="rc-items">
                <li v-for="(item, index) in pendingClassification(row)" :key="item.key || index" class="rc-item">
                  <div class="rc-item-head">
                    <span class="rc-item-tag warn">待核</span>
                    <span class="rc-item-title">{{ item.category_label || item.category }}</span>
                    <span v-if="item.root_cause_label" class="rc-item-cause">{{ item.root_cause_label }}</span>
                    <el-button v-if="item.source_document && item.source_document.route" link type="primary" size="small"
                      @click="go(item.source_document.route)">
                      {{ item.source_document.route_label || item.source_document.no || '查看原单' }}
                    </el-button>
                    <span v-else class="rc-gap" data-testid="item-source-gap">{{ sourceGapText(item) }}</span>
                  </div>
                  <div class="rc-item-values">{{ valuesText(item) }}</div>
                  <div v-if="item.basis" class="rc-item-basis">{{ item.basis }}</div>
                  <div v-if="entriesOf(item).length" class="rc-item-links">
                    <el-button v-for="(entry, entryIndex) in entriesOf(item)" :key="entryIndex"
                      link type="primary" size="small" @click="go(entry.route)">{{ entry.label }}</el-button>
                  </div>
                </li>
              </ul>
            </div>
          </div>
          <div v-if="historyErrors(row).length" class="rc-history" data-testid="history-errors">
            <div class="rc-items-title">
              影响当前余额的历史错误（持续显示，共 {{ historyErrors(row).length }} 项）
            </div>
            <ul class="rc-items">
              <li v-for="(item, index) in historyErrors(row)" :key="item.key || index" class="rc-item"
                data-testid="history-error-item">
                <div class="rc-item-head">
                  <span class="rc-item-tag bad">历史错误</span>
                  <span v-if="item.blocking_condition_label" class="rc-item-tag cond">
                    {{ item.blocking_condition_label }}
                  </span>
                  <span class="rc-item-title">{{ item.category_label || item.category }}</span>
                  <span v-if="item.root_cause_label" class="rc-item-cause">{{ item.root_cause_label }}</span>
                  <span v-if="item.first_anomaly_month" class="rc-item-cause">
                    首次异常 {{ item.first_anomaly_month }}<template v-if="isCarriedOver(item)">（历史结转）</template>
                  </span>
                </div>
                <div class="rc-item-values" data-testid="history-last-confirmed">{{ historyLastConfirmed(item) }}</div>
                <div class="rc-item-values" data-testid="history-current">{{ historyCurrent(item) }}</div>
                <div v-if="item.unreviewed_reason" class="rc-item-basis" data-testid="history-unreviewed-reason">
                  未复核原因：{{ item.unreviewed_reason }}
                </div>
                <div class="rc-item-actions" data-testid="history-actions">
                  <span v-if="historyBlocked" class="rc-item-tag bad" data-testid="history-month-end-blocked">
                    本次月结已拦下
                  </span>
                  <el-button v-if="item.source_document && item.source_document.route" link type="primary" size="small"
                    data-testid="history-source-link" @click="go(item.source_document.route)">
                    {{ sourceActionLabel(item) }}
                  </el-button>
                  <span v-else class="rc-gap" data-testid="history-source-gap">{{ sourceGapText(item) }}</span>
                  <el-button v-for="(entry, entryIndex) in historyEntries(item)" :key="entryIndex"
                    link type="primary" size="small" @click="go(entry.route)">{{ entry.label }}</el-button>
                  <el-button link type="primary" size="small" data-testid="history-recheck"
                    @click="$emit('refresh')">重新核对</el-button>
                </div>
                <div v-if="item.baseline_note" class="rc-item-basis">{{ item.baseline_note }}</div>
              </li>
            </ul>
          </div>
          <div v-if="resolvedHistory(row).length" class="rc-resolved" data-testid="history-resolved">
            <div class="rc-items-title">
              已核清的历史差异（{{ resolvedHistory(row).length }} 项，可查看解除依据与对象）
            </div>
            <ul class="rc-items">
              <li v-for="(item, index) in resolvedHistory(row)"
                :key="`${item.key}-${item.round || 1}-${index}`" class="rc-item" data-testid="history-resolved-item">
                <div class="rc-item-head">
                  <span class="rc-item-tag ok">已核清</span>
                  <span class="rc-item-title">{{ item.category_label || item.category }}</span>
                  <span v-if="item.root_cause_label" class="rc-item-cause">{{ item.root_cause_label }}</span>
                  <span class="rc-item-cause" data-testid="resolved-cleared-month">
                    解除月份 {{ item.cleared_in_month || item.corrected_in_month || '未记录' }}
                  </span>
                </div>
                <div class="rc-item-values" data-testid="resolved-evidence">
                  解除依据：{{ resolvedEvidenceText(item) }}
                </div>
                <div class="rc-item-values" data-testid="resolved-objects">
                  受影响对象：{{ resolvedObjectsText(item) }}
                </div>
                <div class="rc-item-links">
                  <el-button v-if="item.source_document && item.source_document.route" link type="primary" size="small"
                    data-testid="resolved-source-link" @click="go(item.source_document.route)">
                    {{ sourceActionLabel(item) }}
                  </el-button>
                  <span v-else class="rc-gap" data-testid="resolved-source-gap">{{ sourceGapText(item) }}</span>
                </div>
              </li>
            </ul>
          </div>
          <div v-if="row.history_error" class="rc-history-error" data-testid="history-error">
            {{ row.history_error }}
          </div>
        </template>

        <div v-else class="rc-note">{{ row.note }}</div>
      </div>
    </div>

    <div v-if="releaseConditions" class="rc-release" data-testid="release-conditions">
      <div class="rc-release-head">
        <span class="rc-label">放行条件</span>
        <span class="rc-trial-inline" data-testid="release-blocking-mode">{{
          releaseConditions.blocking_enabled
            ? '月结阻断已启用'
            : ((releaseConditions.observation_label || '试运行') + '·只报告')
        }}</span>
        <span class="rc-state" :class="releaseReady ? 'ok' : 'bad'">
          {{ releaseReady ? '未发现放行阻断条件' : `发现 ${releaseBlockers.length} 项放行阻断条件` }}
        </span>
      </div>
      <div class="rc-note">{{ releaseConditions.summary_note || releaseConditions.note }}</div>
      <ul v-if="releaseBlockers.length" class="rc-blockers" data-testid="release-blockers">
        <li v-for="(blocker, index) in releaseBlockers" :key="index">
          <strong>{{ blocker.condition_label }}：</strong>{{ blocker.message }}
        </li>
      </ul>
      <div v-if="releaseConditions.bank" class="rc-meta" data-testid="release-bank">
        银行对账：{{ releaseConditions.bank.state_label }}<template
          v-if="releaseConditions.bank.unreconciled">（仅缺外部调节表，沿用现有规则不阻断）</template>
      </div>
      <div class="rc-meta">
        分类待确认 {{ pendingCountText }} 项，与已证实账务错误分开显示，不当作已证实错账。
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import { useEnumsStore } from '../stores/enums'

const props = defineProps({
  summary: { type: Object, default: null },
})
defineEmits(['refresh'])

const router = useRouter()
const enums = useEnumsStore()
const checks = computed(() => (props.summary?.checks || []))
const observation = computed(() => props.summary?.observation || null)
const observationRules = computed(() => observation.value?.rules || [])
const releaseConditions = computed(() => props.summary?.release_conditions || null)
const releaseReady = computed(() => releaseConditions.value?.ready === true)
const releaseBlockers = computed(() => releaseConditions.value?.blockers || [])
const historyBlocked = computed(() => (
  releaseConditions.value !== null
  && releaseConditions.value.blocking_enabled !== false
  && releaseReady.value === false
))
const pendingCountText = computed(() => {
  const count = releaseConditions.value?.pending_classification_count
  return count === null || count === undefined ? '未读取' : count
})

// 状态词表与配色分组唯一出处 backend/enums.py（经 /api/enums 下发），界面不抄第二份清单
const stateTone = computed(() => enums.getValues('reconciliation_state_tone') || {})
const goodStates = computed(() => new Set(stateTone.value.good || []))
const badStates = computed(() => new Set(stateTone.value.bad || []))

function stateText(row) {
  if (row.key === 'business_reconciliation' && Array.isArray(row.state_labels) && row.state_labels.length > 1) {
    return row.state_labels.join('、')
  }
  return row.state_label || row.state || ''
}

function stateClass(row) {
  if (goodStates.value.has(row.state)) return 'ok'
  if (badStates.value.has(row.state)) return 'bad'
  return 'warn'
}

function coverageText(row) {
  const sections = row.coverage?.sections || []
  return sections.length ? sections.join('、') : '无'
}

function skippedOf(row) {
  return row.coverage?.skipped || []
}

function skipPrefix(skip) {
  return skip.section ? `[${skip.section}] ` : ''
}

function verificationNote(row) {
  return row.verification?.note || ''
}

// 已证实错误与分类待确认由后端按状态分好数组（reconciliation_summary.py），界面不再按 status 字面量过滤
function confirmedErrors(row) {
  return Array.isArray(row.confirmed_errors) ? row.confirmed_errors : []
}

function pendingClassification(row) {
  return Array.isArray(row.pending_classification) ? row.pending_classification : []
}

function historyErrors(row) {
  return row.history_errors || []
}

function resolvedHistory(row) {
  return Array.isArray(row.history_resolved) ? row.history_resolved : []
}

function isCarriedOver(item) {
  return item.carried_over === true
    || item.lifecycle === 'carried_over'
    || item.lifecycle === 'unreviewed'
}

function amountOrUnknown(value) {
  if (value === null || value === undefined || String(value).trim() === '') return '未确认金额'
  return `${value} 元`
}

// 三行分开说清：上次确认金额、本期核对结果（未知不写 0）、处理入口
function historyLastConfirmed(item) {
  const month = item.last_confirmed_month || item.first_anomaly_month || '月份未记录'
  const amount = item.last_confirmed_amount !== undefined && item.last_confirmed_amount !== null
    ? item.last_confirmed_amount
    : item.difference_amount
  return `上次确认：${month} 差额 ${amountOrUnknown(amount)}`
}

function historyCurrent(item) {
  const month = item.last_seen_month || item.first_anomaly_month || '本月'
  if (item.current_difference_amount === null || item.current_difference_amount === undefined) {
    const reason = item.unreviewed_reason || '本期未能重新测得差额'
    return `本期核对：${month} 差额未知（${reason}）`
  }
  return `本期核对：${month} 差额 ${item.current_difference_amount} 元`
}

function historyEntries(item) {
  const entries = item.handling_entry?.entries
    || item.first_anomaly?.handling_entry?.entries
    || []
  const sourceRoute = item.source_document?.route
  return entries.filter(entry => entry.route && entry.route !== sourceRoute)
}

function sourceActionLabel(item) {
  const doc = item.source_document || {}
  if (!doc.route) return ''
  if (doc.kind === 'ledger' || doc.kind === 'account_move') return '查看原凭证'
  return doc.route_label || doc.no || '查看原单'
}

function sourceGapText(item) {
  const doc = item.source_document || {}
  if (doc.found === false) {
    return `来源缺口：${doc.kind_label || '原单'}未找到，不能打开详情`
  }
  return '来源缺口：没有可回查的原单'
}

function resolvedEvidenceText(item) {
  const ev = item.resolution_evidence || {}
  const parts = []
  if (ev.conclusion) parts.push(ev.conclusion)
  const basisLabels = {
    object_evidence: '同对象独立核对相符',
    reversal_recheck: '原凭证冲红复核',
    existing_verifiable_path: '既有可验证核对路径',
  }
  if (ev.basis) parts.push(`依据：${basisLabels[ev.basis] || ev.basis}`)
  if (ev.expected !== undefined && ev.expected !== null) parts.push(`应有 ${ev.expected}`)
  if (ev.actual !== undefined && ev.actual !== null) parts.push(`实际 ${ev.actual}`)
  if (ev.as_of) parts.push(`核对截止 ${ev.as_of}`)
  if (ev.scope) parts.push(`范围：${ev.scope}`)
  if (ev.evidence_identity === 'independent') parts.push('独立证据')
  return parts.length ? parts.join('；') : '依据未记录'
}

function resolvedObjectsText(item) {
  const ev = item.resolution_evidence || {}
  const obj = ev.object || {}
  const parts = []
  if (obj.key) parts.push(obj.key)
  if (item.source_document?.no) parts.push(item.source_document.no)
  const months = Array.isArray(ev.affected_months) && ev.affected_months.length
    ? ev.affected_months
    : (item.months || []).map(row => row.month).filter(Boolean)
  if (months.length) parts.push(`影响月份 ${months.join('、')}`)
  return parts.length ? parts.join('；') : '未记录对象'
}

function valuesText(item) {
  const expected = item.expected_value === null || item.expected_value === undefined ? '未找到' : item.expected_value
  let actual = item.actual_display
  if (actual === null || actual === undefined) {
    actual = item.actual_value === null || item.actual_value === undefined ? '未找到' : item.actual_value
  }
  const direction = item.difference_direction_label ? `；${item.difference_direction_label}` : ''
  return `应有：${expected}；实际：${actual}${direction}`
}

function entriesOf(item) {
  return item.handling_entry?.entries || []
}

function go(route) {
  if (route && router) router.push(route)
}
</script>

<style scoped>
.rc { border: 1px solid var(--border-lighter); border-radius: 12px; padding: 16px; background: var(--bg-elevated); margin-top: 16px; }
.rc-head { display: flex; align-items: baseline; gap: 8px; margin-bottom: 12px; flex-wrap: wrap; }
.rc-title { font-size: 14px; font-weight: 600; color: var(--text-primary); }
.rc-sub { font-size: 12px; color: var(--text-secondary); line-height: 1.5; }
.rc-trial { font-size: 11px; font-weight: 600; padding: 1px 8px; border-radius: 999px; color: var(--warning); background: rgba(230, 162, 60, 0.12); }
.rc-trial-inline { font-size: 11px; font-weight: 600; padding: 1px 6px; border-radius: 4px; color: var(--warning); background: rgba(230, 162, 60, 0.12); }
.rc-observation { font-size: 12px; color: var(--text-regular); line-height: 1.6; margin-bottom: 6px; }
.rc-rules { margin: 0 0 10px; padding-left: 18px; font-size: 12px; color: var(--text-secondary); line-height: 1.6; }
.rc-rows { display: flex; flex-direction: column; gap: 10px; }
.rc-row { border-top: 1px solid var(--border-lighter); padding-top: 10px; }
.rc-row:first-child { border-top: none; padding-top: 0; }
.rc-row-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.rc-label { font-size: 13px; font-weight: 600; color: var(--text-primary); min-width: 96px; }
.rc-state { font-size: 13px; font-weight: 600; }
.rc-state.ok { color: var(--success); }
.rc-state.bad { color: var(--danger); }
.rc-state.warn { color: var(--warning); }
.rc-note { font-size: 12px; color: var(--text-regular); line-height: 1.6; margin-top: 4px; }
.rc-meta { font-size: 12px; color: var(--text-secondary); line-height: 1.6; margin-top: 2px; }
.rc-skips { margin: 4px 0 0; padding-left: 18px; font-size: 12px; color: var(--text-secondary); line-height: 1.6; }
.rc-items-title { font-size: 12px; font-weight: 600; color: var(--text-primary); margin-top: 8px; }
.rc-items { list-style: none; margin: 8px 0 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
.rc-item { border: 1px solid var(--border-lighter); border-radius: 8px; padding: 8px 10px; background: var(--bg-card); }
.rc-item-head { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.rc-item-tag { font-size: 11px; font-weight: 600; padding: 1px 6px; border-radius: 4px; }
.rc-item-tag.bad { color: var(--danger); background: rgba(245, 108, 108, 0.12); }
.rc-item-tag.warn { color: var(--warning); background: rgba(230, 162, 60, 0.12); }
.rc-item-tag.cond { color: var(--danger); background: rgba(245, 108, 108, 0.06); border: 1px solid rgba(245, 108, 108, 0.25); }
.rc-item-tag.ok { color: var(--success); background: rgba(103, 194, 58, 0.12); }
.rc-item-title { font-size: 12px; font-weight: 600; color: var(--text-primary); }
.rc-item-cause { font-size: 12px; color: var(--text-secondary); }
.rc-item-values { font-size: 12px; color: var(--text-regular); line-height: 1.6; margin-top: 2px; }
.rc-item-basis { font-size: 11px; color: var(--text-secondary); line-height: 1.5; margin-top: 2px; }
.rc-item-links { display: flex; gap: 4px; flex-wrap: wrap; margin-top: 2px; }
.rc-item-actions { display: flex; align-items: center; gap: 4px; flex-wrap: wrap; margin-top: 4px; }
.rc-gap { font-size: 12px; color: var(--warning); line-height: 1.5; }
.rc-history { margin-top: 8px; }
.rc-resolved { margin-top: 8px; }
.rc-history-error { font-size: 12px; color: var(--danger); line-height: 1.6; margin-top: 6px; }
.rc-release { border-top: 1px solid var(--border-lighter); margin-top: 12px; padding-top: 10px; }
.rc-release-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.rc-blockers { margin: 6px 0 0; padding-left: 18px; font-size: 12px; color: var(--text-regular); line-height: 1.6; }
</style>
