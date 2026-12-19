<template>
  <div class="fo" v-loading="loading">
    <PageHeader title="财务总览" description="先看关心的指标，再从卡片上的入口核对其原报表或清单。" />
    <p v-if="desktopVisuals" class="page-action-hint fo-dates">资产负债截至 {{ formatDate(reportDate) }} · 损益与现金流：{{ profitLoss.period || '本月' }} · 金额单位：元</p>
    <el-alert v-if="loadErrors" type="warning" :closable="false" show-icon style="margin-bottom:12px;">
      <template #title>
        部分数据加载失败，<el-button type="primary" link @click="loadAll">点击重试</el-button>
      </template>
    </el-alert>
    <!-- Row 1 -->
    <div class="fo-bh"><span class="fo-bt">核心指标</span></div>
    <div class="fo-row">
      <KpiCard label="别人欠我" :value="displayMoney(bs?.accounts_receivable)" data-field="accounts_receivable" color="var(--primary)" border-color="var(--primary)" hint="应收账款 · 查看往来 →" clickable @click="router.push('/finance/receivable/aging')" />
      <KpiCard label="我欠别人" :value="displayMoney(bs?.accounts_payable)" data-field="accounts_payable" color="var(--danger)" border-color="var(--danger)" hint="应付账款 · 查看往来 →" clickable @click="router.push('/finance/receivable/aging')" />
      <KpiCard label="本月净利润" :value="displayMoney(profitLoss.net_profit)" data-field="net_profit" color="var(--success)" border-color="var(--success)" hint="利润总额 − 所得税费用 · 查看利润表 →" clickable @click="openIncomeStatement()" />
      <KpiCard label="库存资金" :value="displayMoney(inventory.total_stock_value)" data-field="inventory_value" color="var(--warning)" border-color="var(--warning)" clickable @click="router.push('/inventory-goods')">
        <template #default>
          <span class="fo-ms">{{ unitText(inventory.total_quantity, '件') }} · {{ alertText }} · 查看库存 →</span>
        </template>
      </KpiCard>
    </div>

    <!-- Row 2: health -->
    <div class="fo-bh"><span class="fo-bt">财务健康度</span><el-button link type="primary" @click="openBalanceSheet">查看资产负债表 →</el-button></div>
    <div class="fo-row">
      <div class="fo-metric" v-for="m in health" :key="m.label">
        <div class="fo-ml">{{ m.label }}</div>
        <div class="fo-mv" style="font-size:20px;display:flex;align-items:center;gap:8px;">
          <span :style="{ color: m.color }">{{ m.value }}</span>
          <span class="fo-badge" :class="m.bc">{{ m.tag }}</span>
        </div>
        <div class="fo-ms">{{ m.formula }}</div>
      </div>
    </div>

    <!-- Row 3: Balance sheet -->
    <div class="fo-bh"><span class="fo-bt">资产负债摘要</span><el-button link type="primary" @click="openBalanceSheet">查看资产负债表 →</el-button></div>
    <div class="fo-tri">
      <div class="fo-tc"><div class="fo-th" style="color:var(--primary);">资产</div>
        <div class="fo-tr"><span>货币资金</span><span class="fo-tv" data-field="monetary_funds">{{ displayMoney(bs?.monetary_funds) }}</span></div>
        <div class="fo-tr"><span>应收账款</span><span class="fo-tv" data-field="accounts_receivable">{{ displayMoney(bs?.accounts_receivable) }}</span></div>
        <div class="fo-tr"><span>存货</span><span class="fo-tv" data-field="inventory">{{ displayMoney(bs?.inventory) }}</span></div>
        <div class="fo-tt"><span>资产总计</span><span data-field="total_assets">{{ displayMoney(bs?.total_assets) }}</span></div>
      </div>
      <div class="fo-tc"><div class="fo-th" style="color:var(--warning);">负债</div>
        <div class="fo-tr"><span>应付账款</span><span class="fo-tv" data-field="accounts_payable">{{ displayMoney(bs?.accounts_payable) }}</span></div>
        <div class="fo-tr"><span>其他应付款</span><span class="fo-tv" data-field="other_payable">{{ displayMoney(bs?.other_payable) }}</span></div>
        <div class="fo-tr"><span>应交税费</span><span class="fo-tv" data-field="tax_payable">{{ displayMoney(bs?.tax_payable) }}</span></div>
        <div class="fo-tt"><span>负债合计</span><span data-field="total_liabilities">{{ displayMoney(bs?.total_liabilities) }}</span></div>
      </div>
      <div class="fo-tc"><div class="fo-th" style="color:var(--success);">权益</div>
        <div class="fo-tr"><span>实收资本</span><span class="fo-tv" data-field="paid_in_capital">{{ displayMoney(bs?.paid_in_capital) }}</span></div>
        <div class="fo-tr"><span>未分配利润</span><span class="fo-tv" data-field="retained_earnings">{{ displayMoney(bs?.retained_earnings) }}</span></div>
        <div class="fo-tt"><span>权益合计</span><span data-field="total_equity">{{ displayMoney(bs?.total_equity) }}</span></div>
      </div>
    </div>

    <!-- Row 4 -->
    <div class="fo-bh"><span class="fo-bt">税务与利润</span></div>
    <div class="fo-quad">
      <div class="fo-qb fo-clickable" @click="router.push('/period-end-tax')"><div class="fo-qh">增值税 <span class="fo-ql-link">查看税务 →</span></div><div class="fo-qr"><span class="fo-ql">应纳税额</span><span class="fo-qv c-danger" data-field="vat_payable">{{ displayMoney(tax.vat_payable) }}</span></div></div>
      <div class="fo-qb fo-clickable" @click="router.push('/period-end-tax')"><div class="fo-qh">企业所得税 <span class="fo-ql-link">查看税务 →</span></div><div class="fo-qr"><span class="fo-ql">应纳税额</span><span class="fo-qv c-warning" data-field="income_tax_amount">{{ displayMoney(tax.income_tax_payable) }}</span></div></div>
      <div class="fo-qb fo-clickable" @click="openIncomeStatement()"><div class="fo-qh">利润速览 <span class="fo-ql-link">查看利润表 →</span></div><div class="fo-qr"><span class="fo-ql">营业收入</span><span class="fo-qv" data-field="revenue">{{ displayMoney(profitLoss.total_revenue) }}</span></div><div class="fo-qr"><span class="fo-ql">净利润</span><span class="fo-qv c-success" data-field="net_profit">{{ displayMoney(profitLoss.net_profit) }}</span></div></div>
      <div class="fo-qb fo-clickable" @click="router.push('/cash-flows')"><div class="fo-qh">现金流量 <span class="fo-ql-link">查看现金流量表 →</span></div><div class="fo-qr"><span class="fo-ql">净现金流</span><span class="fo-qv" :class="cashFlow?.net_cash_flow == null ? '' : (cashFlow.net_cash_flow >= 0 ? 'c-success' : 'c-danger')" data-field="net_cash_flow">{{ displayMoney(cashFlow?.net_cash_flow) }}</span></div></div>
    </div>

    <!-- Row 5: Recent expenses -->
    <div class="fo-bh" style="margin-top:16px;"><span class="fo-bt">近期费用</span><span class="fo-bl" @click="router.push('/expense-outlay')">全部 →</span></div>
    <div class="fo-tbl-wrap" v-if="expenseItems.length">
      <table class="fo-tbl">
        <tr><th style="width:16%;">日期</th><th style="width:14%;">类别</th><th style="width:18%;">金额</th><th>描述</th></tr>
        <tr v-for="e in expenseItems.slice(0,5)" :key="e.id">
          <td>{{ formatDate(e.expense_date) }}</td><td><span class="fo-badge fo-bi">{{ e.category }}</span></td>
          <td style="color:var(--danger);font-weight:600;">-{{ formatMoney(e.amount) }}</td><td style="color:var(--text-secondary);">{{ e.description || '-' }}</td>
        </tr>
      </table>
    </div>
    <div class="fo-tbl-wrap fo-tbl-empty" v-else-if="expenses.status.value === 'error'" data-testid="recent-expenses-error">
      <el-empty description="费用数据读取失败，不能当作没有费用" :image-size="60">
        <el-button size="small" @click="loadExpenses">重新加载</el-button>
      </el-empty>
    </div>
    <div class="fo-tbl-wrap fo-tbl-empty" v-else-if="expenses.status.value === 'success'" data-testid="recent-expenses-empty">
      <el-empty description="暂无费用记录" :image-size="60" />
    </div>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import { formatMoney, formatDate } from '../utils/format'
import { metricText, unitText as unitOf } from '../utils/metricText'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { useFinancialOverview } from '../composables/useDashboardData'
import KpiCard from '../components/KpiCard.vue'
import PageHeader from '../components/PageHeader.vue'
import { useDesktopVisuals } from '../composables/useDesktopVisuals'

const router = useRouter()
const desktopVisuals = useDesktopVisuals()
const openBalanceSheet = () => router.push({ path: '/financial-reports', query: { tab: 'balance-sheet' } })
const openIncomeStatement = () => router.push({ path: '/financial-reports', query: { tab: 'income-statement' } })
// 端点组合、键名翻译、null 三态与错误归并都在 composable 里；本页只负责摆放（#355）。
// 四个指标与工作台共用同一套取数与同一份键名映射，改名不会再出现「改一处漏一处」。
const {
  loading, loadErrors, balanceSheet, openingBalanceExists, cashFlow, expenses, expenseItems,
  inventory, tax, profitLoss, alerts, errors, reportDate, loadAll, loadExpenses
} = useFinancialOverview()

const bs = computed(() => balanceSheet.value)
// 预警数：成功才是真实计数（0 也是真实值），失败与加载中都不许说成「0 项预警」
const alertText = computed(() => {
  const status = alerts.status.value
  if (status === 'loading') return '预警数取数中…'
  if (status === 'error') return '预警数取数失败'
  return `${alerts.data.value.length} 项预警`
})
const displayMoney = (value) => metricText(value, loading.value, formatMoney)
const unitText = (value, unit) => unitOf(value, unit, loading.value)

const health = computed(() => {
  if (!bs.value) return []
  const ta = bs.value.total_assets || 0
  const tl = bs.value.total_liabilities || 0
  const te = bs.value.total_equity || 0
  const ca = bs.value.total_current_assets || 0
  const dR = ta > 0 ? (tl / ta * 100) : 0
  const cR = tl > 0 ? (ca / tl) : 0
  const eR = ta > 0 ? (te / ta * 100) : 0
  const ob = openingBalanceExists.value
  return [
    { label: '资产负债率', value: dR.toFixed(1) + '%', color: dR < 50 ? 'var(--success)' : dR < 70 ? 'var(--warning)' : 'var(--danger)', tag: dR < 50 ? '健康' : dR < 70 ? '注意' : '风险', bc: dR < 50 ? 's' : dR < 70 ? 'w' : 'd', formula: '总负债 ÷ 总资产 × 100%' },
    { label: '流动比率', value: cR.toFixed(2), color: cR > 2 ? 'var(--success)' : cR > 1 ? 'var(--warning)' : 'var(--danger)', tag: cR > 2 ? '良好' : cR > 1 ? '一般' : '紧张', bc: cR > 2 ? 's' : cR > 1 ? 'w' : 'd', formula: '流动资产 ÷ 流动负债' },
    { label: '权益比率', value: eR.toFixed(1) + '%', color: eR > 50 ? 'var(--success)' : eR > 30 ? 'var(--warning)' : 'var(--danger)', tag: eR > 50 ? '稳健' : eR > 30 ? '一般' : '偏低', bc: eR > 50 ? 's' : eR > 30 ? 'w' : 'd', formula: '所有者权益 ÷ 总资产 × 100%' },
    { label: '期初余额', value: ob ? '已设置' : '未设置', color: ob ? 'var(--success)' : 'var(--warning)', tag: ob ? '正常' : '需设置', bc: ob ? 's' : 'w', formula: '' },
  ]
})

useAccountAwareData(loadAll)
</script>

<style scoped>
.fo { animation: ff 0.2s ease; }
.page-title-row { margin-bottom: 16px; }
@keyframes ff { from { opacity: 0; } to { opacity: 1; } }

.fo-row { display: flex; gap: 12px; margin-bottom: 14px; }
.fo-metric { flex: 1; background: var(--bg-card); border: 1px solid var(--border-lighter); border-radius: 10px; padding: 14px 16px; }
.fo-ml { font-size: 12px; color: var(--text-regular); font-weight: 500; margin-bottom: 4px; }
.fo-mv { font-size: 24px; font-weight: 700; letter-spacing: -0.5px; line-height: 1.2; margin-bottom: 2px; }
.fo-ms { font-size: 12px; color: var(--text-secondary); }
.fo-badge { display: inline-block; padding: 1px 8px; border-radius: 4px; font-size: 11px; font-weight: 500; }
.fo-badge.s { background: var(--success-light); color: var(--success); }
.fo-badge.w { background: var(--warning-light); color: var(--warning); }
.fo-badge.d { background: var(--danger-light); color: var(--danger); }
.fo-bi { background: var(--border-lighter); color: var(--text-secondary); }

.fo-clickable { cursor: pointer; transition: transform 0.15s ease, box-shadow 0.15s ease; }
.fo-clickable:hover { transform: translateY(-2px); box-shadow: 0 4px 12px rgba(0, 0, 0, 0.08); }
.fo-ql-link { font-size: 11px; color: var(--text-secondary); font-weight: 400; margin-left: 6px; }
.fo-clickable:hover .fo-ql-link { color: var(--primary); }

.fo-bh { display: flex; justify-content: space-between; align-items: center; margin: 14px 0 10px; }
.fo-bt { font-size: 13px; font-weight: 600; color: var(--text-primary); }
.fo-bl { font-size: 12px; color: var(--text-secondary); cursor: pointer; }
.fo-bl:hover { color: var(--primary); }

.fo-tri { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; margin-bottom: 14px; }
.fo-tc { background: var(--bg-card); border: 1px solid var(--border-lighter); border-radius: 10px; padding: 16px; }
.fo-th { font-size: 13px; font-weight: 600; margin-bottom: 10px; padding-bottom: 8px; border-bottom: 1px solid var(--border-lighter); }
.fo-tr { display: flex; justify-content: space-between; padding: 4px 0; font-size: 13px; color: var(--text-regular); }
.fo-tv { font-weight: 600; }
.fo-tt { display: flex; justify-content: space-between; border-top: 1px solid var(--border-light); margin-top: 6px; padding-top: 8px; font-weight: 700; font-size: 14px; }
.fo-tt span:last-child { color: var(--primary); }

.fo-quad { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; }
.fo-qb { background: var(--bg-card); border: 1px solid var(--border-lighter); border-radius: 8px; padding: 12px 14px; }
.fo-qh { font-size: 12px; font-weight: 600; color: var(--text-secondary); margin-bottom: 6px; }
.fo-qr { display: flex; justify-content: space-between; font-size: 13px; padding: 2px 0; }
.fo-ql { color: var(--text-secondary); }
.fo-qv { font-weight: 700; }

.fo-tbl-wrap { overflow: hidden; border-radius: 8px; border: 1px solid var(--border-lighter); }
.fo-tbl { width: 100%; border-collapse: collapse; }
.fo-tbl th { text-align: left; padding: 9px 14px; font-size: 11px; font-weight: 600; color: var(--text-secondary); border-bottom: 1px solid var(--border-lighter); background: var(--bg-card); }
.fo-tbl td { padding: 9px 14px; font-size: 13px; color: var(--text-regular); border-bottom: 1px solid var(--bg-elevated); background: var(--bg-card); }
.fo-tbl tr:last-child td { border: none; }
.fo-tbl tr:hover td { background: var(--bg-elevated); }
.fo-tbl-empty :deep(.el-empty) { padding: 16px 0; }

.c-primary { color: var(--primary); }
.c-danger { color: var(--danger); }
.c-success { color: var(--success); }
.c-warning { color: var(--warning); }
@media (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .fo-dates { margin-bottom: var(--spacing-3); }
  .fo-bt { font-size: 16px; }
  .fo-row { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: var(--spacing-2); }
  .fo-row > * { min-inline-size: 0; }
}
@media (min-width: 761px) and (max-width: 1000px) and (hover: hover) and (pointer: fine) {
  .fo-row, .fo-quad { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
