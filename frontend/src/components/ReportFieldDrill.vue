<template>
  <div class="rfd-panel" data-testid="report-field-drill">
    <p class="rfd-title">{{ fieldLabel }} · 组成项 {{ contributions.length }} 条（业务明细）</p>
    <el-table v-if="contributions.length" :data="bizRows" size="small" class="rfd-table">
      <el-table-column prop="bizType" label="单据类型" min-width="90" />
      <el-table-column prop="bizDoc" label="单据号" min-width="140" />
      <el-table-column prop="bizCounterparty" label="往来方" min-width="110" />
      <el-table-column prop="bizDate" label="日期" min-width="90" />
      <el-table-column prop="bizAmount" label="净贡献金额" align="right" min-width="110" />
    </el-table>
    <p v-else class="rfd-muted">没有逐笔组成项（金额为 0 或来自期初等无明细来源）。</p>
    <el-collapse class="rfd-audit">
      <el-collapse-item name="audit-moves">
        <template #title>凭证行（审计轨迹）</template>
        <ul v-if="contributions.length" class="rfd-list">
          <li v-for="(item, index) in contributions" :key="`audit-${item.aml_id ?? item.source_id ?? 'x'}-${index}`">
            {{ contributionLineText(item, enumsStore.enums) }}
          </li>
        </ul>
        <p v-else class="rfd-muted">没有逐笔组成项（金额为 0 或来自期初等无明细来源）。</p>
      </el-collapse-item>
    </el-collapse>
    <p class="rfd-note">金额是每条组成项对报表行数值的净贡献，合计以上方行金额为准；「{{ amountGapText }}」= 该来源没有单条金额（期初兜底、聚合口径等）。明细与凭证行两区数据同源，不重复计数。</p>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { useEnumsStore } from '../stores/enums'
import {
  contributionLineText,
  CONTRIBUTION_AMOUNT_GAP_TEXT,
  CONTRIBUTION_COUNTERPARTY_GAP_TEXT,
  CONTRIBUTION_DATE_GAP_TEXT,
} from '../utils/reportTrace'
import { SOURCE_REF_GAP_TEXT, sourceRefLabel } from '../utils/reportFill'
import { formatMoney } from '../utils/format'

const props = defineProps({
  fieldLabel: { type: String, default: '' },
  contributions: { type: Array, default: () => [] },
})

// 单据类型中文名与 /api/enums 的 source_ref_types 同源（#212），不在界面写第二份映射。
const enumsStore = useEnumsStore()
enumsStore.fetchEnums()

const amountGapText = CONTRIBUTION_AMOUNT_GAP_TEXT

// 业务票面明细行：后端 biz_* 字段解析不到时为 null，落显式缺口文本不编造；
// 类型列兜底与凭证行文本同源（sourceRefLabel 走唯一标签表），两区不重复计数。
const bizRows = computed(() => props.contributions.map((item, index) => ({
  key: `${item.aml_id ?? item.source_id ?? 'x'}-${index}`,
  bizType: item.biz_type_label ?? sourceRefLabel(item.source_model || item.source_type, enumsStore.enums),
  bizDoc: item.biz_doc_no || SOURCE_REF_GAP_TEXT,
  bizCounterparty: item.biz_counterparty || CONTRIBUTION_COUNTERPARTY_GAP_TEXT,
  bizDate: item.biz_date || CONTRIBUTION_DATE_GAP_TEXT,
  bizAmount: item.amount == null ? CONTRIBUTION_AMOUNT_GAP_TEXT : formatMoney(item.amount),
})))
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
.rfd-table { font-size: 12px; }
.rfd-audit { margin-top: 6px; border: none; }
.rfd-list { margin: 0; padding-left: 18px; font-size: 12px; color: var(--text-regular); line-height: 1.8; }
.rfd-muted { font-size: 12px; color: var(--text-placeholder); margin: 0; }
.rfd-note { font-size: 12px; color: var(--text-placeholder); margin: 6px 0 0; }
</style>
