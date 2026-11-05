<template>
  <div class="rfd-panel" data-testid="report-field-drill">
    <p class="rfd-title">{{ fieldLabel }} · 组成项 {{ contributions.length }} 条（按凭证行原样列出）</p>
    <ul v-if="contributions.length" class="rfd-list">
      <li v-for="(item, index) in contributions" :key="`${item.aml_id ?? item.source_id ?? 'x'}-${index}`">
        {{ contributionLineText(item, enumsStore.enums) }}
      </li>
    </ul>
    <p v-else class="rfd-muted">没有逐笔组成项（金额为 0 或来自期初等无明细来源）。</p>
    <p class="rfd-note">金额是每条组成项对报表行数值的净贡献，合计以上方行金额为准；「{{ amountGapText }}」= 该来源没有单条金额（期初兜底、聚合口径等）。</p>
  </div>
</template>

<script setup>
import { useEnumsStore } from '../stores/enums'
import { contributionLineText, CONTRIBUTION_AMOUNT_GAP_TEXT } from '../utils/reportTrace'

defineProps({
  fieldLabel: { type: String, default: '' },
  contributions: { type: Array, default: () => [] },
})

// 单据类型中文名与 /api/enums 的 source_ref_types 同源（#212），不在界面写第二份映射。
const enumsStore = useEnumsStore()
enumsStore.fetchEnums()

const amountGapText = CONTRIBUTION_AMOUNT_GAP_TEXT
</script>

<style scoped>
.rfd-panel {
  margin: 6px 0 8px;
  padding: 8px 12px;
  background: var(--bg-elevated);
  border: 1px solid var(--border-lighter);
  border-radius: 8px;
}
.rfd-title { font-size: 12px; font-weight: 600; color: var(--text-primary); margin: 0 0 4px; }
.rfd-list { margin: 0; padding-left: 18px; font-size: 12px; color: var(--text-regular); line-height: 1.8; }
.rfd-muted { font-size: 12px; color: var(--text-placeholder); margin: 0; }
.rfd-note { font-size: 12px; color: var(--text-placeholder); margin: 6px 0 0; }
</style>
