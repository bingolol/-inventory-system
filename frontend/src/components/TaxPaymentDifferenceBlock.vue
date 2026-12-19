<template>
  <section class="paydiff-block" data-testid="tax-payment-differences">
    <p class="paydiff-note">
      申报、正式缴款与缴款登记三个金额各自保留来源和日期，允许暂时不一致；
      差额只展示来源，不自动补税、退税或抵减下期。
    </p>

    <div v-if="focusActive && reportReady" class="paydiff-focus" data-testid="paydiff-focus">
      <span v-if="focusMatched">已聚焦 {{ focusLabel }}：其余属期已隐藏。</span>
      <span v-else>没有找到 {{ focusLabel }} 的差异行，以下显示全部属期。</span>
      <el-button size="small" link @click="emit('clear-focus')">显示全部属期</el-button>
    </div>

    <div v-if="debitBalance && Number(debitBalance.debit_balance) > 0"
         class="paydiff-debit" data-testid="income-tax-debit-balance" role="alert">
      <p class="paydiff-debit-title">
        应交所得税（{{ debitBalance.account_code }} {{ debitBalance.account_name }}）借方余额
        {{ formatMoney(debitBalance.debit_balance) }}：
        <el-tag type="warning" size="small">{{ debitBalance.status_label }}</el-tag>
      </p>
      <p class="paydiff-note">{{ debitBalance.note }}</p>
      <p class="paydiff-note">
        账面已计提 {{ formatMoney(debitBalance.accrued_net) }}；
        缴款净额 {{ formatMoney(debitBalance.paid_net) }}。
      </p>
      <ul v-if="debitBalance.entries?.length" class="paydiff-entries">
        <li v-for="entry in debitBalance.entries" :key="entry.payment_id">
          缴款记录#{{ entry.payment_id }}：{{ formatMoney(entry.amount) }}
          <span v-if="entry.tax_period">· 属期 {{ entry.tax_period }}</span>
          <span v-if="entry.payment_date">· 缴款日 {{ String(entry.payment_date).slice(0, 10) }}</span>
          · 申报快照{{ entry.declaration_snapshot_id ? `#${entry.declaration_snapshot_id}` : '缺（待核）' }}
        </li>
      </ul>
    </div>

    <el-table :data="focusedRows" stripe>
      <template #empty>
        <ReadFeedback :status="differenceResource.status.value" :empty="differenceResource.empty.value"
          error-text="缴款差异读取失败，不能判断是否匹配。" empty-text="查询未发现申报或缴款记录。"
          @retry="fetchData" />
      </template>
      <el-table-column label="税种" width="100">
        <template #default="{ row }">{{ row.tax_type_label }}</template>
      </el-table-column>
      <el-table-column prop="period" label="税款所属期" width="110" />
      <el-table-column label="申报" width="100" align="right">
        <template #default="{ row }">
          <span :class="{ 'paydiff-unknown': row.declared_amount === null }">{{ displayOrUnknown(row.declared_amount) }}</span>
        </template>
      </el-table-column>
      <el-table-column label="正式缴款" width="100" align="right">
        <template #default="{ row }">{{ displayOrUnknown(row.paid_amount) }}</template>
      </el-table-column>
      <el-table-column label="登记合计" width="100" align="right">
        <template #default="{ row }">{{ displayOrUnknown(row.registered_amount) }}</template>
      </el-table-column>
      <el-table-column label="差额（申报−实缴合计）" width="150" align="right">
        <template #default="{ row }">
          <span v-if="row.difference === null" class="paydiff-unknown">未知</span>
          <el-tag v-else-if="row.difference !== 0" type="warning" size="small">{{ displayOrUnknown(row.difference) }}</el-tag>
          <span v-else>{{ displayOrUnknown(row.difference) }}</span>
        </template>
      </el-table-column>
      <el-table-column label="状态" width="150">
        <template #default="{ row }">
          <el-tag :type="row.status === 'matched' ? 'success' : 'warning'" size="small">{{ row.status_label }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="来源与日期" min-width="280">
        <template #default="{ row }">
          <div class="paydiff-source">
            <div>申报：{{ declaredSourceText(row.declared_source) }}</div>
            <div>缴款：{{ paidSourceText(row.paid_source) }}</div>
            <div>登记：{{ registeredSourceText(row.registered_source) }}</div>
          </div>
        </template>
      </el-table-column>
    </el-table>

    <ul class="paydiff-notes">
      <li v-for="note in notes" :key="note">{{ note }}</li>
    </ul>
  </section>
</template>

<script setup>
// 税款缴款差异区块（#289）：三口径并列只展示，不调平、不改任何数字。
// 申报侧缺快照显示「未知」而不是 0；登记行保留双日期与待核标记。
// #296：222105 借方余额（缴款已入账、计提未核实）以「性质待核」警示区并列展示。
import { computed } from 'vue'
import ReadFeedback from './ReadFeedback.vue'
import { useAccountStore } from '../stores/account'
import { httpReadResource } from '../composables/readAdapters'
import { decodeFields, RESOURCE_SUCCESS } from '../composables/readResource'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { getPaymentDifferences } from '../api/taxDeclaration'
import { formatMoney } from '../utils/format'
import {
  declaredSourceText, displayOrUnknown, paidSourceText, registeredSourceText,
} from '../utils/taxPayment'
import { useEnumsStore } from '../stores/enums'

// 税种标签唯一出处 /api/enums 的 payment_tax_type 域（#374）；域失败显示待核实，未知值不露内部标识
const enumsStore = useEnumsStore()
const taxTypeLabel = value => {
  if (enumsStore.status === 'loading') return '税种加载中'
  if (enumsStore.status === 'error') return '税种待核实'
  try {
    return enumsStore.domainOptions('payment_tax_type')
      .find(option => option.value === value)?.label ?? '未知税种'
  } catch {
    return '税种待核实'
  }
}

// period/tax 来自待办直达（PeriodEndTax 透传 query 参数），用于定位到对应属期；
// 只改变展示范围，不改任何金额、状态与计数
const props = defineProps({
  period: { type: String, default: '' },
  tax: { type: String, default: '' },
})

const accountStore = useAccountStore()
const differenceResource = httpReadResource({
  request: getPaymentDifferences,
  key: () => accountStore.currentAccountId,
  decode: raw => ({ ...raw, ...decodeFields(raw, { rows: 'array' }, { label: '缴款差异' }) }),
  isEmpty: report => report.rows.length === 0,
  label: '缴款差异',
})
const reportReady = computed(() => differenceResource.status.value === RESOURCE_SUCCESS)
const report = computed(() => reportReady.value ? differenceResource.data.value : null)
const rows = computed(() => report.value?.rows || [])
const notes = computed(() => report.value?.notes || [])
const debitBalance = computed(() => report.value?.income_tax_debit_balance || null)

const summary = computed(() => ({
  rows: rows.value.length,
  unmatched: rows.value.filter(row => row.status !== 'matched').length,
}))

const focusActive = computed(() => Boolean(props.period || props.tax))
const focusLabel = computed(() =>
  [props.tax ? taxTypeLabel(props.tax) : '', props.period].filter(Boolean).join(' '))
const focusMatched = computed(() => rows.value.some(row =>
  (!props.period || row.period === props.period) && (!props.tax || row.tax_type === props.tax)))
const focusedRows = computed(() => {
  if (!focusActive.value) return rows.value
  const matched = rows.value.filter(row =>
    (!props.period || row.period === props.period) && (!props.tax || row.tax_type === props.tax))
  // 聚焦参数没有对应差异行时不装作没有数据：回退显示全部属期
  return matched.length ? matched : rows.value
})

const emit = defineEmits(['loaded', 'unavailable', 'clear-focus'])
defineExpose({ summary })

const fetchData = async () => {
  emit('unavailable')
  await differenceResource.reload()
  if (reportReady.value) emit('loaded', summary.value)
}

useAccountAwareData(fetchData)
</script>

<style scoped>
.paydiff-note { color: var(--text-regular); font-size: 13px; line-height: 1.6; margin: 0 0 10px; }
.paydiff-focus { margin: 0 0 10px; padding: 8px 14px; border: 1px solid var(--el-color-primary-light-7, #d9ecff); border-radius: 6px; background: var(--el-color-primary-light-9, #ecf5ff); font-size: 13px; color: var(--text-regular); display: flex; align-items: center; gap: 10px; }
.paydiff-unknown { color: var(--el-color-warning-dark-2); }
.paydiff-source { font-size: 12px; line-height: 1.7; color: var(--text-regular); }
.paydiff-notes { margin: 10px 0 0; padding-left: 20px; color: var(--text-placeholder); font-size: 12px; line-height: 1.8; }
.paydiff-debit { margin: 0 0 10px; padding: 10px 14px; border: 1px solid var(--el-color-warning-light-5, #f3d19e); border-radius: 6px; background: var(--el-color-warning-light-9, #fdf6ec); }
.paydiff-debit-title { margin: 0 0 6px; font-size: 13px; font-weight: 600; color: var(--el-color-warning-dark-2, #b88230); }
.paydiff-entries { margin: 0; padding-left: 20px; font-size: 12px; line-height: 1.8; color: var(--text-regular); }
</style>
