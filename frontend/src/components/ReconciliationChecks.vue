<template>
  <div v-if="summary && checks.length" class="rc" data-testid="reconciliation-checks">
    <div class="rc-head">
      <span class="rc-title">核对结果</span>
      <span class="rc-sub">{{ summary.scope }}</span>
    </div>
    <div class="rc-rows">
      <div v-for="row in checks" :key="row.key" class="rc-row" :data-testid="`check-row-${row.key}`">
        <div class="rc-row-head">
          <span class="rc-label">{{ row.label }}</span>
          <span class="rc-state" :class="stateClass(row)">{{ stateText(row) }}</span>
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
          <ul v-if="(row.items || []).length" class="rc-items" data-testid="business-items">
            <li v-for="(item, index) in row.items" :key="item.key || index" class="rc-item">
              <div class="rc-item-head">
                <span class="rc-item-tag" :class="item.status === 'difference' ? 'bad' : 'warn'">
                  {{ item.status === 'difference' ? '有差异' : '待核' }}
                </span>
                <span class="rc-item-title">{{ item.category_label || item.category }}</span>
                <span v-if="item.root_cause_label" class="rc-item-cause">{{ item.root_cause_label }}</span>
                <el-button v-if="item.source_document && item.source_document.route" link type="primary" size="small"
                  @click="go(item.source_document.route)">
                  {{ item.source_document.route_label || item.source_document.no || '查看原单' }}
                </el-button>
              </div>
              <div class="rc-item-values">{{ valuesText(item) }}</div>
              <div v-if="item.basis" class="rc-item-basis">{{ item.basis }}</div>
              <div v-if="entriesOf(item).length" class="rc-item-links">
                <el-button v-for="(entry, entryIndex) in entriesOf(item)" :key="entryIndex"
                  link type="primary" size="small" @click="go(entry.route)">{{ entry.label }}</el-button>
              </div>
            </li>
          </ul>
        </template>

        <div v-else class="rc-note">{{ row.note }}</div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { useRouter } from 'vue-router'

const props = defineProps({
  summary: { type: Object, default: null },
})

const router = useRouter()
const checks = computed(() => (props.summary?.checks || []))

const GOOD_STATES = new Set(['balanced', 'verified_in_scope', 'confirmed', 'ready', 'closed'])
const BAD_STATES = new Set(['unbalanced', 'differences_found', 'unconfirmed', 'blocked', 'unavailable'])

function stateText(row) {
  if (row.key === 'business_reconciliation' && Array.isArray(row.state_labels) && row.state_labels.length > 1) {
    return row.state_labels.join('、')
  }
  return row.state_label || row.state || ''
}

function stateClass(row) {
  if (GOOD_STATES.has(row.state)) return 'ok'
  if (BAD_STATES.has(row.state)) return 'bad'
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
.rc-items { list-style: none; margin: 8px 0 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
.rc-item { border: 1px solid var(--border-lighter); border-radius: 8px; padding: 8px 10px; background: var(--bg-card); }
.rc-item-head { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.rc-item-tag { font-size: 11px; font-weight: 600; padding: 1px 6px; border-radius: 4px; }
.rc-item-tag.bad { color: var(--danger); background: rgba(245, 108, 108, 0.12); }
.rc-item-tag.warn { color: var(--warning); background: rgba(230, 162, 60, 0.12); }
.rc-item-title { font-size: 12px; font-weight: 600; color: var(--text-primary); }
.rc-item-cause { font-size: 12px; color: var(--text-secondary); }
.rc-item-values { font-size: 12px; color: var(--text-regular); line-height: 1.6; margin-top: 2px; }
.rc-item-basis { font-size: 11px; color: var(--text-secondary); line-height: 1.5; margin-top: 2px; }
.rc-item-links { display: flex; gap: 4px; flex-wrap: wrap; margin-top: 2px; }
</style>
