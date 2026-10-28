<template>
  <div class="rule-detail" data-testid="report-rule-detail">
    <div class="rule-title">
      <strong>{{ rule.id }}</strong>
      <span v-if="title && title !== rule.id"> · {{ title }}</span>
    </div>

    <div v-if="pending" class="rule-gap" data-testid="rule-gap">
      规则待补充：{{ gapReason }}
    </div>
    <div v-else-if="loading || !detail" class="rule-muted">正在读取规则详情…</div>
    <template v-else>
      <p><strong>定义：</strong>{{ definition || '规则未说明' }}</p>
      <p data-testid="rule-why"><strong>为什么放这里：</strong>{{ whyText }}</p>
      <p>
        <strong>常见错误：</strong>
        <span v-if="commonErrors.length">{{ commonErrors.join('；') }}</span>
        <span v-else>规则未补充常见错误</span>
      </p>
      <p><strong>生效期：</strong>{{ effectivePeriod || '规则未说明生效期' }}</p>
      <p data-testid="rule-sources">
        <strong>来源：</strong>
        <template v-if="sources.length">
          <span v-for="(source, index) in sources" :key="`${source.title}-${index}`" class="rule-source">
            <a v-if="source.url" :href="source.url" target="_blank" rel="noopener">{{ sourceLabel(source) }}</a>
            <span v-else>{{ sourceLabel(source) }}</span>
            <span v-if="source.excerpt" class="rule-muted">（{{ source.excerpt }}）</span>
          </span>
        </template>
        <span v-else>规则未提供来源</span>
      </p>
      <p data-testid="rule-impact"><strong>填错影响：</strong>{{ impact }}</p>
    </template>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { extractRuleWhy, ruleGapText, ruleImpactText } from '../utils/reportFill'

const props = defineProps({
  rule: { type: Object, required: true },
  detail: { type: Object, default: null },
  loading: { type: Boolean, default: false },
})

const pending = computed(() => props.rule.id === 'RULE-PENDING'
  || ['gap', 'missing', 'error'].includes(props.detail?.status)
  || !!props.detail?.gap_reason)
const gapReason = computed(() => ruleGapText(props.rule, props.detail))
const title = computed(() => props.detail?.title || props.rule.title || '')
const definition = computed(() => String(props.detail?.body || '').trim())
const whyText = computed(() => extractRuleWhy(definition.value) || '规则未说明')
const commonErrors = computed(() => (props.detail?.common_errors || []).filter(Boolean))
const effectivePeriod = computed(() =>
  props.detail?.effective_period || props.rule.effective_period || '')
const sources = computed(() => props.detail?.sources || [])
const impact = computed(() =>
  ruleImpactText(props.detail?.links || props.rule.targets || []))

function sourceLabel(source) {
  const parts = [source.title, source.document_no, source.publish_date].filter(Boolean)
  return parts.length ? parts.join(' · ') : (source.url || '未命名来源')
}
</script>

<style scoped>
.rule-detail { padding: 6px 8px; border-left: 3px solid var(--el-color-primary-light-5); margin: 8px 0; }
.rule-title { margin-bottom: 6px; }
.rule-detail p { margin: 4px 0; line-height: 1.6; }
.rule-gap { color: var(--el-color-warning-dark-2); }
.rule-muted { color: var(--text-placeholder); font-size: 12px; }
.rule-source { display: block; }
</style>
