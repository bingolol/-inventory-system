<template>
  <div class="kr" data-testid="knowledge-rules-page">
    <div class="page-title-row"><span class="page-title">规则库</span></div>
    <el-alert type="info" :closable="false" show-icon class="kr-note"
      title="规则库只读：页面和数字下钻都按 rule_id 读取规则，不把正文复制到其他文档；规则修改走 YAML 与 seed 脚本。" />

    <section class="kr-section">
      <h3>检索</h3>
      <div class="kr-search-bar">
        <el-select v-model="targetValue" clearable filterable
          placeholder="全部范围：报表行 / 科目 / 税种 / 业务场景 / 交易场景"
          class="kr-select" data-testid="kr-search-target">
          <el-option-group v-for="group in targetGroups" :key="group.type" :label="group.label">
            <el-option v-for="item in group.options" :key="item.value"
              :label="item.display" :value="item.value" />
          </el-option-group>
        </el-select>
        <el-input v-model="keyword" clearable class="kr-keyword"
          placeholder="关键词：rule_id、标题、正文、学习卡" data-testid="kr-search-keyword"
          @keyup.enter="search" />
        <el-button type="primary" :loading="rulesLoading" data-testid="kr-search-button"
          @click="search">查询</el-button>
        <el-button :disabled="rulesLoading" @click="resetSearch">重置</el-button>
      </div>
      <p class="kr-hint">
        可按报表行、科目、税种、业务场景、交易场景或关键词检索；目标没有规则时显示显式缺口，不把空白当作已覆盖。
      </p>
      <el-alert v-if="rulesError" type="error" :closable="false" :title="rulesError" />
    </section>

    <section v-if="searchGaps.length" data-testid="kr-search-gaps">
      <h3>目标缺口（{{ searchGaps.length }}）</h3>
      <table class="kr-table">
        <thead>
          <tr><th>范围</th><th>目标</th><th>状态</th><th>原因</th></tr>
        </thead>
        <tbody>
          <tr v-for="item in searchGaps" :key="`${item.target_type}:${item.target_key}`">
            <td>{{ TARGET_TYPE_LABELS[item.target_type] || item.target_type }}</td>
            <td>{{ targetLabel(item) }}</td>
            <td><span class="kr-badge" :class="`is-${item.status}`">{{ statusLabel(item.status) }}</span></td>
            <td>{{ item.gap_reason || '规则待补充' }}</td>
          </tr>
        </tbody>
      </table>
    </section>

    <section>
      <h3>规则（{{ rules.length }}）</h3>
      <p class="kr-hint" data-testid="kr-learning-card-count">
        全库学习卡 {{ learningCardCount }} / {{ libraryTotal || libraryRules.length }}
        <template v-if="rulesWithoutCard.length">
          ；待补充 {{ rulesWithoutCard.length }} 条：
          {{ rulesWithoutCard.map(item => item.rule_id).join('、') }}
        </template>
        <template v-else>；全部规则都有学习卡</template>
      </p>
      <template v-if="rules.length">
        <div class="kr-table-wrap">
          <table class="kr-table" data-testid="kr-rules-table">
            <thead>
              <tr>
                <th>rule_id</th><th>标题</th><th>版本</th><th>状态</th>
                <th>生效期</th><th>主来源</th><th>关联目标</th>
              </tr>
            </thead>
            <tbody>
              <template v-for="rule in rules" :key="ruleKey(rule)">
                <tr>
                  <td>
                    <button type="button" class="kr-link" data-testid="kr-rule-toggle"
                      @click="toggleRule(rule)">{{ rule.rule_id }}</button>
                  </td>
                  <td>{{ rule.title }}</td>
                  <td>v{{ rule.version }}</td>
                  <td>
                    <span class="kr-badge" :class="`is-${rule.status}`">{{ ruleStatusText(rule) }}</span>
                  </td>
                  <td>{{ rule.effective_period }}</td>
                  <td>{{ sourceText(rule) }}</td>
                  <td>{{ linksText(rule.links) }}</td>
                </tr>
                <tr v-if="expandedKey === ruleKey(rule)" class="kr-detail-row">
                  <td colspan="7">
                    <ReportRuleDetail :rule="ruleRef(rule)" :detail="rule" />
                  </td>
                </tr>
              </template>
            </tbody>
          </table>
        </div>
      </template>
      <p v-else-if="!rulesLoading" class="kr-empty">
        没有匹配规则；若目标有显式缺口，会显示在上方，不当作已覆盖。
      </p>
    </section>

    <section data-testid="kr-coverage">
      <h3>覆盖矩阵</h3>
      <el-alert v-if="coverageError" type="error" :closable="false" :title="coverageError" />
      <div v-else class="kr-counts">
        <div v-for="card in summaryCards" :key="card.key" class="kr-count"
          :data-testid="`kr-count-${card.key}`">
          <span class="kr-count-label">{{ card.label }}</span>
          <strong class="kr-count-value">{{ card.value }}</strong>
          <span class="kr-count-hint">{{ card.hint }}</span>
        </div>
      </div>
      <table v-if="coverageGroups.length" class="kr-table" data-testid="kr-coverage-table">
        <thead>
          <tr><th>分组</th><th>目标数</th><th>已覆盖</th><th>缺口合计</th><th>待核实</th><th>缺失</th><th>冲突</th></tr>
        </thead>
        <tbody>
          <tr v-for="group in coverageGroups" :key="group.label">
            <td>{{ group.label }}</td>
            <td>{{ group.total }}</td>
            <td>{{ group.active }}</td>
            <td>{{ group.gaps }}</td>
            <td>{{ group.pending }}</td>
            <td>{{ group.missing }}</td>
            <td>{{ group.conflicts }}</td>
          </tr>
        </tbody>
      </table>
    </section>

    <section data-testid="kr-gap-list">
      <h3>缺口清单（{{ gapItems.length }}）</h3>
      <table v-if="!coverageError && gapItems.length" class="kr-table">
        <thead>
          <tr><th>范围</th><th>目标</th><th>状态</th><th>规则</th><th>原因</th></tr>
        </thead>
        <tbody>
          <tr v-for="item in gapItems" :key="`${item.target_type}:${item.target_key}`">
            <td>{{ TARGET_TYPE_LABELS[item.target_type] || item.target_type }}</td>
            <td>{{ targetLabel(item) }}</td>
            <td><span class="kr-badge" :class="`is-${item.status}`">{{ statusLabel(item.status) }}</span></td>
            <td>{{ item.rule_id ? `${item.rule_id} v${item.version ?? '-'}` : '规则待补充' }}</td>
            <td>
              {{ item.gap_reason || '规则待补充' }}
              <span v-if="item.pending_rule_ids?.length" class="kr-muted">
                （待核实：{{ item.pending_rule_ids.join('、') }}）
              </span>
            </td>
          </tr>
        </tbody>
      </table>
      <p v-else-if="!coverageError" class="kr-empty">没有缺口；missing/冲突仍会单独统计，不静默。</p>
      <p v-else class="kr-empty">覆盖数据读取失败，缺口清单不可用，不能当作“没有缺口”。</p>

      <div v-if="pendingRuleItems.length" class="kr-pending" data-testid="kr-pending-rules">
        <h4>active 目标下的待核实规则（{{ pendingRuleItems.length }}）</h4>
        <ul>
          <li v-for="item in pendingRuleItems" :key="`${item.target_type}:${item.target_key}`">
            {{ targetLabel(item) }}：{{ item.rule_id }} 下仍有
            {{ item.pending_rule_ids.join('、') }} 待核实，不把目标降级。
          </li>
        </ul>
      </div>
    </section>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import {
  getKnowledgeCoverage, getKnowledgeGaps, listKnowledgeRules,
} from '../api/knowledge'
import { handleError } from '../utils/errorHandler'
import ReportRuleDetail from '../components/ReportRuleDetail.vue'
import { useEnumsStore } from '../stores/enums'

const enumsStore = useEnumsStore()

const TARGET_TYPE_LABELS = {
  report_line: '报表行', account: '科目', tax_type: '税种', business_scene: '业务场景',
  transaction_scene: '交易场景',
}
const TARGET_TYPES = ['report_line', 'account', 'tax_type', 'business_scene', 'transaction_scene']
const STATEMENT_LABELS = {
  balance_sheet: '资产负债表', income_statement: '利润表', cash_flow_statement: '现金流量表',
}
// 税种标签唯一出处 /api/enums 的 knowledge_tax_type（backend/enums.KnowledgeTaxType）。
// 知识规则目标域与缴款域取值不同（cit vs income_tax），这里只认知识域。
const taxTypeLabel = (key) => enumsStore.getLabel('knowledge_tax_type', key) || key
const SCENE_LABELS = {
  small_scale: '小规模纳税人', general: '一般纳税人',
  wage: '工资个税', export_or_exempt: '出口/免税',
}
const TRANSACTION_SCENE_LABELS = {
  sales: '销售', purchase: '采购', sales_return: '退货', discount: '折扣',
  wage: '工资', fixed_asset: '固定资产', intangible_asset: '无形资产',
  expense: '费用', personal_advance: '个人垫付', asset_impairment: '资产减值',
  non_operating: '营业外', deemed_sale: '视同销售',
  bank_reconciliation: '银行对账', long_term_prepaid: '长期待摊', reports: '报表',
}
const STATUS_LABELS = {
  active: '已覆盖', gap: '显式缺口', waived: '暂不建规则',
  pending: '待核实', missing: '缺失', conflict: '冲突',
}

const coverage = ref(null)
const gaps = ref(null)
const rules = ref([])
const libraryRules = ref([])
const libraryTotal = ref(0)
const searchGaps = ref([])
const targetValue = ref('')
const keyword = ref('')
const rulesLoading = ref(false)
const rulesError = ref('')
const coverageError = ref('')
const expandedKey = ref('')

function statementLabel(statement) {
  return STATEMENT_LABELS[statement] || statement
}

function targetLabel(item) {
  const type = item?.target_type
  const key = String(item?.target_key ?? '')
  if (type === 'report_line') {
    const [statement, line] = key.split(':')
    const raw = String(item?.label || '')
    const name = raw.replace(`${statement} 第${line}行`, '').trim()
    return `${statementLabel(statement)}第${line}行${name ? ` ${name}` : ''}`
  }
  if (type === 'tax_type') return `税种 ${taxTypeLabel(key)}`
  if (type === 'business_scene') return `业务场景 ${SCENE_LABELS[key] || key}`
  if (type === 'transaction_scene') return `交易场景 ${TRANSACTION_SCENE_LABELS[key] || key}`
  if (type === 'account') return `科目 ${item?.label || key}`
  return item?.label || key
}

function linkLabel(link) {
  const type = link?.target_type
  const key = String(link?.target_key ?? '')
  if (type === 'report_line') {
    const [statement, line] = key.split(':')
    return `${statementLabel(statement)}第${line}行`
  }
  if (type === 'account') return `科目 ${key}`
  if (type === 'tax_type') return `税种 ${taxTypeLabel(key)}`
  if (type === 'business_scene') return `业务场景 ${SCENE_LABELS[key] || key}`
  if (type === 'transaction_scene') return `交易场景 ${TRANSACTION_SCENE_LABELS[key] || key}`
  return `${type} ${key}`
}

function linksText(links) {
  return (links || []).map(linkLabel).join('、') || '关联目标待补充'
}

function statusLabel(status) {
  return STATUS_LABELS[status] || status || '未知'
}

function ruleStatusText(rule) {
  const label = statusLabel(rule.status)
  return rule.verification_status === 'pending' ? `${label}（待核实）` : label
}

function sourceText(rule) {
  const source = rule.primary_source
  if (!source) return '来源待补充'
  return [source.title, source.document_no].filter(Boolean).join(' · ')
    || source.url || '来源待补充'
}

function ruleKey(rule) {
  return `${rule.rule_id}-${rule.version}`
}

function ruleRef(rule) {
  return {
    id: rule.rule_id,
    title: rule.title,
    effective_period: rule.effective_period,
    gap_reason: rule.gap_reason || '',
  }
}

function toggleRule(rule) {
  const key = ruleKey(rule)
  expandedKey.value = expandedKey.value === key ? '' : key
}

const coverageTargets = computed(() => {
  const value = coverage.value
  if (!value) return []
  const groups = [
    ...Object.values(value.reports || {}),
    value.accounts, value.taxes, value.business_scenes, value.transaction_scenes,
  ].filter(Boolean)
  const seen = new Set()
  const items = []
  for (const group of groups) {
    for (const item of group.items || []) {
      const key = `${item.target_type}:${item.target_key}`
      if (seen.has(key)) continue
      seen.add(key)
      items.push({ ...item, value: key, display: targetLabel(item) })
    }
  }
  return items
})

const targetGroups = computed(() => TARGET_TYPES.map(type => ({
  type,
  label: TARGET_TYPE_LABELS[type],
  options: coverageTargets.value.filter(item => item.target_type === type),
})))

const summaryCards = computed(() => {
  const summary = coverage.value?.summary || {}
  return [
    { key: 'active', label: '已覆盖', value: summary.active ?? 0,
      hint: '目标有可核验的 active 规则' },
    { key: 'gap', label: '显式缺口', value: summary.gap ?? 0,
      hint: '已登记原因、但还没有可核验规则的目标' },
    { key: 'gaps', label: '缺口合计', value: summary.gaps ?? 0,
      hint: 'API gaps = 显式缺口 + 豁免 + 待核实 + 缺失 + 冲突' },
    { key: 'pending', label: '待核实', value: summary.pending ?? 0,
      hint: '规则存在但来源待核实' },
    { key: 'missing', label: '缺失', value: summary.missing ?? 0,
      hint: '既无规则也无显式缺口' },
    { key: 'conflicts', label: '冲突', value: summary.conflicts ?? 0,
      hint: '版本或主来源无法唯一解析' },
  ]
})

const coverageGroups = computed(() => {
  const value = coverage.value
  if (!value) return []
  return [
    { label: '资产负债表', group: value.reports?.balance_sheet },
    { label: '利润表', group: value.reports?.income_statement },
    { label: '现金流量表', group: value.reports?.cash_flow_statement },
    { label: '科目', group: value.accounts },
    { label: '税种', group: value.taxes },
    { label: '业务场景', group: value.business_scenes },
    { label: '交易场景', group: value.transaction_scenes },
  ].filter(row => row.group)
    .map(row => ({ label: row.label, ...row.group }))
})

const gapItems = computed(() => gaps.value?.items || [])
const pendingRuleItems = computed(() => gaps.value?.pending_rule_items || [])
const learningCardCount = computed(
  () => libraryRules.value.filter(rule => rule.learning_card?.definition).length)
const rulesWithoutCard = computed(
  () => libraryRules.value.filter(rule => !rule.learning_card?.definition))

function knowledgeParams() {
  const accountId = Number(localStorage.getItem('currentAccountId') || '')
  return Number.isInteger(accountId) && accountId > 0 ? { account_id: accountId } : {}
}

async function loadCoverage() {
  try {
    coverage.value = await getKnowledgeCoverage(knowledgeParams())
  } catch (err) {
    coverageError.value = handleError(err, { defaultMsg: '读取覆盖矩阵失败' }).message
  }
}

async function loadGaps() {
  try {
    gaps.value = await getKnowledgeGaps(knowledgeParams())
  } catch (err) {
    coverageError.value = handleError(err, { defaultMsg: '读取缺口清单失败' }).message
  }
}

async function search() {
  rulesLoading.value = true
  rulesError.value = ''
  searchGaps.value = []
  try {
    const params = knowledgeParams()
    if (targetValue.value) {
      const [targetType, ...rest] = targetValue.value.split(':')
      params.target_type = targetType
      params.target_key = rest.join(':')
    }
    if (keyword.value.trim()) params.q = keyword.value.trim()
    const filtered = Boolean(params.target_type || params.q)
    const result = await listKnowledgeRules(params)
    rules.value = result.items || []
    if (!filtered) {
      libraryRules.value = result.items || []
      libraryTotal.value = result.total ?? libraryRules.value.length
    }
    searchGaps.value = (result.gaps || []).filter(
      item => item.target_key && item.target_key !== '<filter>')
  } catch (err) {
    rules.value = []
    rulesError.value = handleError(err, { defaultMsg: '检索规则失败' }).message
  } finally {
    rulesLoading.value = false
  }
}

function resetSearch() {
  targetValue.value = ''
  keyword.value = ''
  search()
}

onMounted(async () => {
  await Promise.all([loadCoverage(), loadGaps()])
  await search()
})
</script>

<style scoped>
.kr { display: flex; flex-direction: column; gap: 18px; }
.page-title-row { margin-bottom: -6px; }
.kr-note { margin-bottom: 2px; }
.kr-section h3, .kr h3 { margin: 0 0 10px; }
.kr-search-bar { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
.kr-select { width: 340px; }
.kr-keyword { width: 300px; }
.kr-hint, .kr-muted { color: var(--text-placeholder); font-size: 12px; }
.kr-hint { margin: 8px 0 0; }
.kr-table-wrap { max-height: 540px; overflow: auto; }
.kr-table { width: 100%; border-collapse: collapse; font-size: 13px; }
.kr-table th, .kr-table td {
  padding: 6px 8px; border-bottom: 1px solid var(--el-border-color-lighter);
  text-align: left; vertical-align: top;
}
.kr-table th { position: sticky; top: 0; background: var(--el-fill-color-light); }
.kr-detail-row td { background: var(--el-fill-color-lighter); }
.kr-link {
  padding: 0; border: none; background: none; color: var(--el-color-primary);
  cursor: pointer; font: inherit;
}
.kr-link:hover { text-decoration: underline; }
.kr-badge {
  display: inline-block; padding: 1px 8px; border-radius: 10px;
  background: var(--el-fill-color); font-size: 12px;
}
.kr-badge.is-active { color: var(--el-color-success); background: var(--el-color-success-light-9); }
.kr-badge.is-pending { color: var(--el-color-warning); background: var(--el-color-warning-light-9); }
.kr-badge.is-missing, .kr-badge.is-conflict {
  color: var(--el-color-danger); background: var(--el-color-danger-light-9);
}
.kr-empty { color: var(--text-placeholder); }
.kr-counts { display: flex; gap: 12px; flex-wrap: wrap; margin-bottom: 12px; }
.kr-count {
  display: flex; flex-direction: column; gap: 2px; min-width: 150px;
  padding: 10px 14px; border-radius: 8px; background: var(--el-fill-color-lighter);
}
.kr-count-label { font-size: 12px; color: var(--text-secondary); }
.kr-count-value { font-size: 22px; font-variant-numeric: tabular-nums; }
.kr-count-hint { font-size: 11px; color: var(--text-placeholder); }
.kr-pending { margin-top: 14px; }
.kr-pending h4 { margin: 0 0 6px; }
.kr-pending ul { margin: 0; padding-left: 20px; line-height: 1.8; }
</style>
