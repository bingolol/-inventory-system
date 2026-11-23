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
      <div v-if="caseJudgement" class="rule-case" data-testid="rule-case-judgement">
        <div class="rule-case-title">本例判断</div>
        <template v-if="caseJudgement.status === 'applicable'">
          <p data-testid="rule-case-basis"><strong>依据：</strong>{{ caseJudgement.basis }}</p>
          <ul v-if="(caseJudgement.facts || []).length" class="rule-case-facts"
            data-testid="rule-case-facts">
            <li v-for="fact in caseJudgement.facts" :key="fact.label">
              {{ fact.label }}：{{ fact.value }}
            </li>
          </ul>
        </template>
        <p v-else class="rule-case-manual" data-testid="rule-case-manual">
          需人工判断：{{ caseJudgement.basis || '该规则没有可计算条件' }}
        </p>
      </div>
      <div class="rule-card" data-testid="rule-learning-card">
        <div class="rule-card-title">
          学习卡<span v-if="!hasCard" class="rule-muted">（待补充）</span>
        </div>
        <p data-testid="rule-card-definition"><strong>定义：</strong>{{ cardText('definition') }}</p>
        <p data-testid="rule-card-judge-points"><strong>判断要点：</strong>{{ cardText('judge_points') }}</p>
        <p data-testid="rule-card-common-errors"><strong>常见错误：</strong>{{ cardErrors }}</p>
        <p data-testid="rule-card-impact">
          <strong>填错影响：</strong>{{ impact }}
          <span v-if="cardImpact" class="rule-muted">（规则说明：{{ cardImpact }}）</span>
        </p>
      </div>
      <p><strong>规则正文：</strong>{{ definition || '规则未说明' }}</p>
      <p data-testid="rule-why"><strong>为什么放这里：</strong>{{ whyText }}</p>
      <p v-if="!hasCard">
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
      <el-button
        v-if="props.rule.id && props.rule.id !== 'RULE-PENDING'"
        link type="primary" size="small" class="learn-more"
        data-testid="rule-learn-guide-link"
        @click="$router.push({ path: '/accounting-guide', query: { rule: props.rule.id, from: 'rule' } })"
      >
        到「学财会」看这一课的完整讲法 →
      </el-button>
    </template>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { extractRuleWhy, ruleGapText, ruleImpactText } from '../utils/reportFill'
import { useEnumsStore } from '../stores/enums'

const enumsStore = useEnumsStore()

const props = defineProps({
  rule: { type: Object, required: true },
  detail: { type: Object, default: null },
  judgement: { type: Object, default: null },
  loading: { type: Boolean, default: false },
})

const pending = computed(() => props.rule.id === 'RULE-PENDING'
  || ['gap', 'missing', 'error'].includes(props.detail?.status)
  || !!props.detail?.gap_reason)
const gapReason = computed(() => ruleGapText(props.rule, props.detail))
const caseJudgement = computed(() => props.judgement || props.rule?.case_judgement || null)
const title = computed(() => props.detail?.title || props.rule.title || '')
const definition = computed(() => String(props.detail?.body || '').trim())
const whyText = computed(() => extractRuleWhy(definition.value) || '规则未说明')
const commonErrors = computed(() => (props.detail?.common_errors || []).filter(Boolean))
const effectivePeriod = computed(() =>
  props.detail?.effective_period || props.rule.effective_period || '')
const sources = computed(() => props.detail?.sources || [])
const impact = computed(() =>
  ruleImpactText(props.detail?.links || props.rule.targets || [], enumsStore.enums))
const learningCard = computed(() => {
  const card = props.detail?.learning_card
  return card && typeof card === 'object' ? card : null
})
const hasCard = computed(() => !!learningCard.value && Object.keys(learningCard.value).length > 0)
const cardImpact = computed(() => {
  const value = learningCard.value?.impact
  return typeof value === 'string' && value.trim() ? value.trim() : ''
})

function cardText(field) {
  const value = learningCard.value?.[field]
  return typeof value === 'string' && value.trim() ? value.trim() : '待补充'
}

const cardErrors = computed(() => {
  const value = learningCard.value?.common_errors
  if (Array.isArray(value)) return value.filter(Boolean).join('；') || '待补充'
  return typeof value === 'string' && value.trim() ? value.trim() : '待补充'
})

function sourceLabel(source) {
  const parts = [source.title, source.document_no, source.publish_date].filter(Boolean)
  return parts.length ? parts.join(' · ') : (source.url || '未命名来源')
}
</script>

<style scoped>
.rule-detail { padding: 6px 8px; border-left: 3px solid var(--el-color-primary-light-5); margin: 8px 0; }
.rule-title { margin-bottom: 6px; }
.rule-detail p { margin: 4px 0; line-height: 1.6; }
.rule-card {
  margin: 4px 0 8px;
  padding: 8px 10px;
  border-radius: 6px;
  background: var(--el-fill-color-lighter);
}
.rule-card-title { margin-bottom: 4px; font-weight: 600; }
.rule-case {
  margin: 4px 0 8px;
  padding: 8px 10px;
  border-radius: 6px;
  background: var(--el-color-primary-light-9);
}
.rule-case-title { margin-bottom: 4px; font-weight: 600; }
.rule-case p { margin: 4px 0; }
.rule-case-facts { margin: 4px 0 0; padding-left: 20px; line-height: 1.7; }
.rule-case-manual { color: var(--el-color-warning-dark-2); }
.rule-gap { color: var(--el-color-warning-dark-2); }
.rule-muted { color: var(--text-placeholder); font-size: 12px; }
.rule-source { display: block; }
.learn-more { margin-top: 4px; padding-left: 0; }
</style>
