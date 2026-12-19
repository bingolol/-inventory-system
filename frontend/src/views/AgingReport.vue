<template>
  <div>
    <el-card shadow="never">
      <template #header>
        <div class="card-header">
          <span class="page-title">往来管理</span>
          <div style="display:flex;gap:8px;align-items:center;">
            <el-radio-group v-model="partnerType" @change="onPartnerTypeChange">
              <el-radio value="customer">客户</el-radio>
              <el-radio value="supplier">供应商</el-radio>
            </el-radio-group>
          </div>
        </div>
      </template>

      <el-tabs v-model="activeTab">
        <el-tab-pane label="对账汇总" name="summary">
          <FilterBar hint="先选客户或供应商，再查期间。找到往来方后打开该行明细，核对期末欠款来自哪些单据。" @search="loadReconciliations" @reset="resetRcFilter">
            <el-date-picker v-model="rcFilter.start_date" type="date" value-format="YYYY-MM-DD" placeholder="开始日期" />
            <el-date-picker v-model="rcFilter.end_date" type="date" value-format="YYYY-MM-DD" placeholder="结束日期" />
          </FilterBar>

          <p v-if="appliedRc && rcResource.status.value === RESOURCE_SUCCESS" class="page-action-hint" data-testid="reconcile-applied-period">已查询：{{ formatDate(appliedRc.start_date) }} 至 {{ formatDate(appliedRc.end_date) }}</p>
          <el-alert v-if="rcResult.summary?.balance_status === 'needs_review'" type="warning" :closable="false"
            title="有退货与资金记录或依据不全，欠款待核；不要按零或原单金额催款。" />
          <div v-if="rcResult.summary" class="rc-stats">
            <div class="rc-stat"><span class="rc-stat-label">对方数量</span><span class="rc-stat-value">{{ rcResult.summary.partner_count }}</span></div>
            <div class="rc-stat"><span class="rc-stat-label">期初欠款</span><span class="rc-stat-value c-primary">{{ formatRcAmount(rcResult.summary.total_opening) }}</span></div>
            <div class="rc-stat"><span class="rc-stat-label">本期发生（净）</span><span class="rc-stat-value c-warning">{{ formatRcAmount(rcResult.summary.total_current) }}</span></div>
            <div v-if="rcResult.summary.balance_status" class="rc-stat"><span class="rc-stat-label">实物退货冲减</span><span class="rc-stat-value">{{ formatRcAmount(rcResult.summary.total_noncash_return_reduction) }}</span></div>
            <div class="rc-stat"><span class="rc-stat-label">已收/已付</span><span class="rc-stat-value c-success">{{ formatRcAmount(rcResult.summary.total_paid) }}</span></div>
            <div class="rc-stat"><span class="rc-stat-label">期末欠款</span><span class="rc-stat-value c-danger">{{ formatRcAmount(rcResult.summary.total_closing) }}</span></div>
            <div class="rc-stat"><span class="rc-stat-label">发票金额</span><span class="rc-stat-value" style="color:#9b59b6;">{{ formatMoney(rcResult.summary.total_invoice) }}</span></div>
          </div>

          <el-table v-if="rcResult.items?.length" :data="rcResult.items" stripe border style="width:100%">
            <el-table-column prop="partner_name" label="对方名称" min-width="150" />
            <el-table-column prop="opening_balance" label="期初欠款" min-width="110" align="right">
              <template #default="{ row }">{{ formatRcAmount(row.opening_balance) }}</template>
            </el-table-column>
            <el-table-column prop="current_amount" label="本期发生（净）" min-width="110" align="right">
              <template #default="{ row }">{{ formatRcAmount(row.current_amount) }}</template>
            </el-table-column>
            <el-table-column v-if="rcResult.summary?.balance_status" prop="noncash_return_reduction" label="实物退货冲减" min-width="120" align="right">
              <template #default="{ row }">{{ formatRcAmount(row.noncash_return_reduction ?? (row.balance_status === 'needs_review' ? null : 0)) }}</template>
            </el-table-column>
            <el-table-column prop="paid_amount" label="已收/已付" min-width="110" align="right">
              <template #default="{ row }">{{ formatRcAmount(row.paid_amount) }}</template>
            </el-table-column>
            <el-table-column prop="closing_balance" label="期末欠款" min-width="110" align="right">
              <template #default="{ row }"><span :class="row.closing_balance>0?'text-danger':''">{{ formatRcAmount(row.closing_balance) }}</span></template>
            </el-table-column>
            <el-table-column prop="invoice_amount" label="发票金额" min-width="110" align="right">
              <template #default="{ row }">¥{{ formatMoney(row.invoice_amount) }}</template>
            </el-table-column>
            <el-table-column prop="order_count" label="单据数" min-width="80" align="center" />
            <el-table-column prop="unpaid_orders" label="未结清" min-width="80" align="center">
              <template #default="{ row }"><span class="status-badge danger" v-if="row.unpaid_orders>0">{{ row.unpaid_orders }}</span><span v-else class="text-muted">{{ row.unpaid_orders === null ? '待核' : '-' }}</span></template>
            </el-table-column>
            <el-table-column label="操作" width="80" align="center">
              <template #default="{ row }"><el-button type="primary" size="small" text @click.stop="showDetail(row)">明细</el-button></template>
            </el-table-column>
          </el-table>
          <ReadFeedback v-else :status="rcResource.status.value" :empty="rcResource.empty.value"
            error-text="对账汇总读取失败，不能用于催款或付款。" empty-text="查询期间内没有往来明细。"
            @retry="loadReconciliations" />
        </el-tab-pane>

        <el-tab-pane label="账龄分析" name="aging">
          <FilterBar hint="账龄用来判断拖欠多长时间；逐笔对单要回到对账汇总，并核对收付款与原单。" @search="loadAging" @reset="resetAging">
            <el-select v-model="partnerId" placeholder="选择往来单位" filterable :disabled="!partners.length" style="width:240px;">
              <el-option v-for="p in partners" :key="p.id" :label="p.name" :value="p.id" />
            </el-select>
            <el-date-picker v-model="asOfDate" type="date" placeholder="截止日期" value-format="YYYY-MM-DD" />
          </FilterBar>

          <ReadFeedback v-if="!partners.length" :status="partnersResource.status.value" :empty="partnersResource.empty.value"
            error-text="往来单位读取失败，无法选择对账对象。" empty-text="当前类别还没有可查询的往来单位。"
            @retry="loadPartners" />
          <div v-else>
            <template v-if="agResult">
              <p class="page-action-hint" data-testid="aging-applied-date">已查询截至：{{ formatDate(appliedAging.date) }}</p>
              <div class="ag-balance"><span class="ag-balance-label">{{ partnerType==='customer'?'客户':'供应商' }}应收/应付余额</span><span class="ag-balance-value">{{ formatRcAmount(agResult.balance) }}</span></div>
              <el-table :data="agingRows" stripe style="margin-top:16px;">
                <template #empty><el-empty description="暂无账龄数据" /></template>
                <el-table-column prop="bucket" label="账龄区间" min-width="160" />
                <el-table-column label="金额" align="right" min-width="200">
                  <template #default="{ row }">{{ row.amount == null ? '待核' : formatMoney(row.amount) }}</template>
                </el-table-column>
              </el-table>
            </template>
            <ReadFeedback v-else-if="appliedAging" :status="agResource.status.value"
              error-text="账龄分析读取失败，未取得该日期的余额。" empty-text="没有逐笔账龄数据。"
              @retry="loadAging" />
            <el-empty v-else description="请选择往来单位和截止日，再查询账龄。" />
          </div>
        </el-tab-pane>
      </el-tabs>
    </el-card>

    <el-drawer v-model="drawerVisible" :title="`${detailTarget?.name || ''} - 对账明细`" size="700px">
      <FlowGuidance title="核对本期往来组成">
        看原日期、款项状态与期末欠款；显示「待核」时不要按零或照原单金额催款。
      </FlowGuidance>
      <p v-if="detailTarget" class="page-action-hint">汇总期间：{{ formatDate(detailTarget.period.start_date) }} 至 {{ formatDate(detailTarget.period.end_date) }}</p>
      <ReadFeedback v-if="detailTarget && !detailResult" :status="detailResource.status.value"
        error-text="这条往来明细读取失败，请重试。" empty-text="没有可显示的业务明细。"
        @retry="detailResource.reload()" />
      <div v-if="detailResult">
        <el-alert v-if="detailResult.balance_status === 'needs_review'" type="warning" :closable="false"
          title="退货与资金记录或依据不全，欠款待核。" />
        <div style="display:flex;gap:12px;margin-bottom:16px;">
          <div style="flex:1;text-align:center;"><span style="font-size:12px;color:var(--text-secondary);display:block;">期初欠款</span><span style="font-size:18px;font-weight:700;">{{ formatRcAmount(detailResult.opening_balance) }}</span></div>
          <div style="flex:1;text-align:center;"><span style="font-size:12px;color:var(--text-secondary);display:block;">本期发生（净）</span><span style="font-size:18px;font-weight:700;">{{ formatRcAmount(detailResult.current_amount) }}</span></div>
          <div v-if="detailResult.balance_status" style="flex:1;text-align:center;"><span style="font-size:12px;color:var(--text-secondary);display:block;">实物退货冲减</span><span>{{ formatRcAmount(detailResult.noncash_return_reduction) }}</span></div>
          <div style="flex:1;text-align:center;"><span style="font-size:12px;color:var(--text-secondary);display:block;">期末欠款</span><span style="font-size:18px;font-weight:700;">{{ formatRcAmount(detailResult.closing_balance) }}</span></div>
        </div>
        <el-table :data="detailResult.items" stripe border size="small">
          <el-table-column prop="date" label="日期" min-width="100" />
          <el-table-column prop="description" label="描述" min-width="160" />
          <el-table-column prop="amount" label="金额" min-width="100" align="right">
            <template #default="{ row }">¥{{ formatMoney(row.amount) }}</template>
          </el-table-column>
          <el-table-column prop="payment_status" label="状态" min-width="80" align="center">
            <template #default="{ row }">
              <span v-if="row.payment_status === 'noncash_return'">实物退货</span>
              <StatusTag v-else-if="enumsReady" :status="row.payment_status" type="payment_status"
                :label="row.payment_status === 'invoice' ? '发票' : null" />
              <span v-else class="text-muted">-</span>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </el-drawer>
  </div>
</template>

<script setup>
import FlowGuidance from '../components/FlowGuidance.vue'
import { ref, computed, watch } from 'vue'
import { getPartnerReceivable } from '../api/finance'
import { getCustomers, getSuppliers } from '../api/partners'
import { getReconciliations, getReconciliationDetail } from '../api/common'
import { formatDate, formatMoney } from '../utils/format'
import { today, getMonthRange } from '../utils/date'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { useEnumsStore } from '../stores/enums'
import ReadFeedback from '../components/ReadFeedback.vue'
import { useAccountStore } from '../stores/account'
import { httpReadResource } from '../composables/readAdapters'
import { decodeFields, decodeNumbers, RESOURCE_SUCCESS } from '../composables/readResource'
import FilterBar from '../components/FilterBar.vue'
import StatusTag from '../components/StatusTag.vue'

const enumsStore = useEnumsStore()
const enumsReady = computed(() => enumsStore.loaded && !!enumsStore.enums)

const activeTab = ref('summary')
const partnerType = ref('customer')

const accountStore = useAccountStore()
const dataKey = params => JSON.stringify([accountStore.currentAccountId, partnerType.value, params])
const defaultRcFilter = () => ({ start_date: getMonthRange().start, end_date: today() })
const rcFilter = ref(defaultRcFilter())
const appliedRc = ref(null)
const detailTarget = ref(null)
const drawerVisible = ref(false)
const formatRcAmount = value => value == null ? '待核' : `¥${formatMoney(value)}`
const rcResource = httpReadResource({
  request: () => getReconciliations(appliedRc.value),
  key: () => dataKey(appliedRc.value),
  decode: raw => decodeFields(raw, { summary: 'object', items: 'array' }, { label: '对账汇总' }),
  isEmpty: result => result.items.length === 0,
  label: '对账汇总',
})
const rcResult = computed(() => rcResource.status.value === RESOURCE_SUCCESS ? rcResource.data.value : {})
const detailResource = httpReadResource({
  request: () => getReconciliationDetail({ ...detailTarget.value.period, partner_id: detailTarget.value.id }),
  key: () => dataKey(detailTarget.value),
  decode: raw => {
    const { items } = decodeFields(raw, { items: 'array' }, { label: '对账明细' })
    return { ...raw, items }
  },
  label: '对账明细',
})
const detailResult = computed(() => detailResource.status.value === RESOURCE_SUCCESS ? detailResource.data.value : null)

function loadReconciliations() {
  drawerVisible.value = false
  detailTarget.value = null
  detailResource.invalidate()
  appliedRc.value = { ...rcFilter.value, party_type: partnerType.value }
  return rcResource.reload()
}

function showDetail(row) {
  if (!appliedRc.value || rcResource.status.value !== RESOURCE_SUCCESS) return
  // 明细沿用汇总的查询类别与日期，不读表头尚未应用的选择。
  detailTarget.value = { id: row.partner_id, name: row.partner_name, period: appliedRc.value }
  drawerVisible.value = true
  return detailResource.reload()
}

const partnerId = ref(null)
const asOfDate = ref(today())
const appliedAging = ref(null)
const partnersResource = httpReadResource({
  request: () => (partnerType.value === 'customer' ? getCustomers : getSuppliers)({ page_size: 1000 }),
  key: () => dataKey(null),
  decode: raw => decodeFields(raw, { items: 'array' }, { label: '往来单位' }).items,
  isEmpty: items => items.length === 0,
  label: '往来单位',
})
const partners = computed(() => partnersResource.status.value === RESOURCE_SUCCESS ? partnersResource.data.value : [])
const agResource = httpReadResource({
  request: () => getPartnerReceivable(appliedAging.value.id, { partner_type: appliedAging.value.kind, as_of_date: appliedAging.value.date }),
  key: () => dataKey(appliedAging.value),
  decode: raw => ({ ...raw, ...decodeNumbers(raw, ['balance'], { label: '账龄余额' }) }),
  label: '账龄分析',
})
const agResult = computed(() => appliedAging.value && agResource.status.value === RESOURCE_SUCCESS ? agResource.data.value : null)
function clearAging() {
  appliedAging.value = null
  agResource.invalidate()
}
watch(partnerId, clearAging)

function resetRcFilter() {
  rcFilter.value = defaultRcFilter()
  loadReconciliations()
}
function resetAging() {
  asOfDate.value = today()
  clearAging()
}
const AGING_BUCKET_LABELS = {
  '0-30': '未逾期（0-30天）',
  '31-60': '31-60天',
  '61-90': '61-90天',
  '90+': '90天以上',
}
const agingRows = computed(() => {
  if (!agResult.value?.aging) return []
  return Object.entries(agResult.value.aging).map(([bucket, amount]) => ({
    bucket: AGING_BUCKET_LABELS[bucket] || bucket,
    amount: amount == null || amount === '' ? null : Number(amount),
  }))
})

function loadPartners() {
  partnerId.value = null
  clearAging()
  return partnersResource.reload()
}
function onPartnerTypeChange() {
  loadReconciliations()
  loadPartners()
}
function loadAging() {
  if (!partnerId.value) return
  appliedAging.value = { id: partnerId.value, kind: partnerType.value, date: asOfDate.value }
  return agResource.reload()
}

useAccountAwareData(loadReconciliations, loadPartners)
// 深链/刷新直接打开本页时也要有枚举，详情里的付款状态才能显示中文
enumsStore.fetchEnums()
</script>

<style scoped>
.rc-stats { display:flex; gap:12px; margin-bottom:16px; flex-wrap:wrap; }
.rc-stat { flex:1; min-width:120px; background:var(--bg-card); border:1px solid var(--border-lighter); border-radius:10px; padding:12px 14px; text-align:center; }
.rc-stat-label { display:block; font-size:11px; color:var(--text-secondary); margin-bottom:4px; }
.rc-stat-value { font-size:20px; font-weight:700; }
.ag-balance { background:linear-gradient(135deg,var(--primary-light),var(--primary-light)); border:1px solid var(--border-light); border-radius:12px; padding:16px 20px; display:flex; justify-content:space-between; align-items:center; }
.ag-balance-label { font-size:14px; color:var(--text-regular); }
.ag-balance-value { font-size:24px; font-weight:700; color:var(--primary); }
.c-primary { color:var(--primary); } .c-warning { color:var(--warning); } .c-success { color:var(--success); } .c-danger { color:var(--danger); }
.text-danger { color:var(--danger); } .text-muted { color:var(--text-placeholder); }
</style>
