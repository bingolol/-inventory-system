<template>
  <div class="d" v-loading="loading">
    <header class="page-title-row">
      <div><h1 class="page-title">工作台</h1></div>
      <div class="d-quick" data-testid="workbench-quick">
        <el-button @click="router.push('/intake?upload=1')">上传资料</el-button>
        <el-button type="primary" @click="router.push('/daily')">记一笔</el-button>
      </div>
    </header>
    <el-alert v-if="loadErrors" type="warning" :closable="false" show-icon style="margin-bottom:12px;">
      <template #title>
        部分数据加载失败，<el-button type="primary" link @click="loadAll">点击重试</el-button>
      </template>
    </el-alert>
    <div class="overview-caption">{{ profitLoss.period }} · 金额单位：元</div>

    <!-- Row 1: 4 metrics -->
    <div class="d-row d-metrics">
      <div class="d-c">
        <div class="d-ct">
          <span class="d-cl">本月利润</span>
          <span class="d-bdg" :class="profitLoss.net_profit > 0 ? 'd-bdg-su' : 'd-bdg-da'" v-if="profitLoss.net_profit !== null && profitLoss.net_profit !== 0">
            {{ profitLoss.net_profit > 0 ? '盈利' : '亏损' }}
          </span>
        </div>
        <div class="d-cv" data-field="net_profit">{{ moneyText(profitLoss.net_profit) }}</div>
        <details class="metric-detail"><summary>查看利润明细</summary>
        <div class="d-ci"><span class="d-cil">收入</span><span class="d-civ" data-field="total_revenue">{{ moneyText(profitLoss.total_revenue) }}</span></div>
        <div class="d-ci"><span class="d-cil">成本</span><span class="d-civ" data-field="total_cost">{{ moneyText(profitLoss.total_cost) }}</span></div>
        <div class="d-ci"><span class="d-cil">费用</span><span class="d-civ" data-field="total_expenses">{{ moneyText(profitLoss.total_expenses) }}</span></div>
        <div class="d-ci"><span class="d-cil">毛利</span><span class="d-civ" data-field="gross_profit">{{ moneyText(profitLoss.gross_profit) }}</span></div>
        <div class="d-ci"><span class="d-cil">本月销售笔数</span><span class="d-civ">{{ countText(profitLoss.sale_count) }}</span></div>
        </details>
      </div>
      <div class="d-c">
        <div class="d-cl">待收款</div>
        <div class="d-cv" data-field="total_receivable">{{ moneyText(receivable.total_receivable) }}</div>
        <div class="d-cp">客户尚未付清的钱</div>
      </div>
      <div class="d-c">
        <div class="d-cl">待付款</div>
        <div class="d-cv" data-field="total_payable">{{ moneyText(receivable.total_payable) }}</div>
        <div class="d-cp">尚未付清的货款</div>
      </div>
      <div class="d-c">
        <div class="d-cl">库存占用资金</div>
        <div class="d-cv">{{ moneyText(inventory.total_stock_value) }}</div>
        <div class="d-cp">现有库存的成本</div>
      </div>
    </div>


    <section class="workbench-actions" aria-label="需要你处理">
      <h2>需要你处理</h2>
      <p v-if="actionsEmpty" class="actions-empty">当前没有需要处理的事项。</p>
      <DashboardTodo compact workbench @state="actionStates.todos = $event">
        <DashboardFacts workbench @state="actionStates.facts = $event" />
      </DashboardTodo>
    </section>

    <!-- 库存与经营趋势 -->
    <div class="d-row" style="flex:1;">
      <div class="d-main">
        <div class="d-box">
          <div class="d-bh"><div><h2 class="d-bt">库存情况</h2><p class="stock-context">{{ unitText(inventory.total_quantity, '件') }} · {{ unitText(inventory.product_count, '种商品') }} · {{ countText(inventory.low_stock_count) }} 项提醒</p></div><el-button link type="primary" @click="router.push('/supply-chain')">查看全部</el-button></div>
          <table class="d-tbl" v-if="alertList.length">
            <tr><th>商品</th><th>编码</th><th style="width:60px;">库存</th><th style="width:110px;">状态</th></tr>
            <tr v-for="a in alertList.slice(0,5)" :key="a.product_id">
              <td style="font-weight:500;">{{ a.product_name }}</td>
              <td style="color:var(--text-placeholder);">{{ a.product_sku }}</td>
              <td :style="{ color: a.quantity < 0 ? 'var(--danger)' : 'var(--warning)', fontWeight:600 }">{{ a.quantity }}</td>
              <td><span class="d-bg" :class="a.quantity < 0 ? 'd-bd' : 'd-bw'">{{ a.quantity < 0 ? '负库存' : '低于预警线' }}</span></td>
            </tr>
          </table>
          <!-- 读取失败与「确实没有预警」是两件事：失败时给重试入口，不得宣称库存状况良好 -->
          <div v-else-if="alerts.status.value === 'error'" data-testid="alerts-error" style="padding:16px 0;text-align:center;color:var(--danger);font-size:13px;">
            库存预警读取失败：{{ alerts.errorMessage.value }}
            <el-button type="primary" link @click="alerts.reload()">重新读取</el-button>
          </div>
          <div v-else-if="alerts.status.value === 'loading'" style="padding:16px 0;text-align:center;color:var(--text-placeholder);font-size:13px;">取数中…</div>
          <div v-else data-testid="alerts-empty" style="padding:16px 0;text-align:center;color:var(--text-placeholder);font-size:13px;">暂无预警，库存状况良好</div>
        </div>
      </div>

      <div class="d-side">
        <div class="d-box" style="height:100%;">
          <div class="d-bh"><h2 class="d-bt">销售与采购</h2><span style="font-size:13px;color:var(--text-secondary);">近{{ trendDays }}天</span></div>
          <p v-if="errors.trend" class="chart-message">趋势数据加载失败，请点击页面上方重试。</p>
          <p v-else-if="!trendData.length" class="chart-message">{{ loading ? '正在加载趋势…' : '暂无趋势数据' }}</p>
          <v-chart v-else :option="trendOption" autoresize style="height:240px;" />
        </div>
      </div>
    </div>
    <details class="board-sources"><summary>查看统计口径与来源</summary><p>本月利润按 {{ profitLoss.period }} 利润表统计；待收款与待付款取账内应收账款、应付账款余额；库存占用资金取现有库存成本。销售笔数取已完成订单数量。待办与业务状态只反映系统内已登记的记录。</p></details>
  </div>
</template>

<script setup>
import { computed, reactive } from 'vue'
import { useRouter } from 'vue-router'
import VChart from 'vue-echarts'
import { use } from 'echarts/core'
import { LineChart } from 'echarts/charts'
import { GridComponent, TooltipComponent, LegendComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import { useDashboardData } from '../composables/useDashboardData'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { moneyText as moneyOf, unitText as unitOf, metricText } from '../utils/metricText'
import DashboardTodo from '../components/DashboardTodo.vue'
import DashboardFacts from '../components/DashboardFacts.vue'

use([LineChart, GridComponent, TooltipComponent, LegendComponent, CanvasRenderer])
const router = useRouter()
const actionStates = reactive({ todos: null, facts: null })
const actionsEmpty = computed(() => Object.values(actionStates).every(state => state && !state.loading && !state.error && state.count === 0))
const { loading, profitLoss, inventory, receivable, alerts, trendData, trendDays, errors, loadErrors, loadAll } = useDashboardData()

// 预警列表的成功值：status=success 时 data 才是合法数组；其余状态一律空（模板按状态分支）
const alertList = computed(() => (alerts.status.value === 'success' ? alerts.data.value : []))

// null 表示这个字段没取到数（请求失败或响应缺键），不能折叠成 0/0.00 冒充真实数据。
// 加载中与失败要分开：还没回来时显示「取数中…」，否则页面会在数据到达前先宣称取数失败。
// 三种状态与文案统一由 utils/metricText 定义，两个看板共用同一份（#355）。
const moneyText = (value) => moneyOf(value, loading.value)
const countText = (value) => metricText(value, loading.value)
// 数值字段的占位与金额同型（#338）；单位（件/种）只在有真实数值时跟着显示
const unitText = (value, unit) => unitOf(value, unit, loading.value)

const trendOption = computed(() => {
  const d = trendData.value
  if (!d?.length) return {}
  return {
    legend: { top: 0, textStyle: { color: '#67645f', fontSize: 12 } },
    tooltip: { trigger: 'axis', formatter: (p) => `<b>${d[p[0].dataIndex]?.date || ''}</b><br/>${p.map(x => x.marker + ' ' + x.seriesName + ': ¥' + Number(x.value).toLocaleString()).join('<br/>')}` },
    grid: { left: 12, right: 16, top: 24, bottom: 12, containLabel: true },
    xAxis: { type: 'category', data: d.map(v => { const x = v.date?.split('-'); return x?.length >= 3 ? `${x[1]}/${x[2]}` : v.date }), axisLabel: { fontSize: 12, color: '#67645f' }, axisLine: { lineStyle: { color: '#e8e4dc' } } },
    yAxis: { type: 'value', splitLine: { lineStyle: { color: '#e8e4dc' } }, axisLabel: { fontSize: 12, color: '#67645f' } },
    series: [
      { name: '销售', type: 'line', itemStyle: { color: '#d97757' }, smooth: true, data: d.map(v => v.sale_amount ?? 0), lineStyle: { color: '#d97757', width: 2 }, areaStyle: { color: 'rgba(217,119,87,0.08)' }, symbol: 'none' },
      { name: '采购', type: 'line', itemStyle: { color: '#9c87f5' }, smooth: true, data: d.map(v => v.purchase_amount ?? 0), lineStyle: { color: '#9c87f5', width: 2 }, areaStyle: { color: 'rgba(156,135,245,0.08)' }, symbol: 'none' }
    ]
  }
})

useAccountAwareData(loadAll)
</script>

<style scoped>
.d { min-width: 0; --text-secondary: #67645f; --text-placeholder: #716d66; }
.page-title-row { display: flex; align-items: center; justify-content: space-between; gap: 16px; flex-wrap: wrap; margin-bottom: 20px; }
h1 { margin: 0; }
.d-quick { display: flex; gap: 8px; }
.overview-caption { color: var(--text-secondary); font-size: 13px; margin-bottom: 14px; }
.d-row { display: flex; gap: 20px; margin-bottom: 20px; }
.d-metrics { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); border-bottom: 1px solid var(--border-light); padding-bottom: 24px; margin-bottom: 24px; }
.d-c { min-width: 0; padding-right: 16px; }
.d-ct { display: flex; justify-content: space-between; align-items: baseline; gap: 8px; }
.d-cl { font-size: 14px; color: var(--text-secondary); font-weight: 400; margin-bottom: 8px; }
.d-bdg { font-size: 12px; padding: 2px 8px; border-radius: 8px; }
.d-bdg-su { background: var(--success-light); color: var(--success); }
.d-bdg-da { background: var(--danger-light); color: var(--danger); }
.d-cv { color: var(--text-primary); font-size: 26px; line-height: 1.4; font-variant-numeric: tabular-nums; font-weight: 600; overflow-wrap: anywhere; }
.d-ci { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; padding: 3px 0; font-size: 13px; }
.d-cil { color: var(--text-secondary); }
.d-civ { font-weight: 500; color: var(--text-regular); font-variant-numeric: tabular-nums; }
.d-cp { font-size: 13px; line-height: 1.7; color: var(--text-secondary); margin-top: 8px; }
.metric-detail { margin-top: 8px; font-size: 13px; color: var(--text-secondary); }
.metric-detail summary, .board-sources summary { cursor: pointer; width: fit-content; }
.workbench-actions { background: var(--bg-card); border: 1px solid var(--border-light); border-radius: 12px; padding: 20px 24px; margin-bottom: 24px; }
.workbench-actions > h2 { margin: 0 0 2px; font-size: 18px; }
.actions-empty, .stock-context { font-size: 13px; color: var(--text-secondary); margin: 8px 0 0; }
.d-main, .d-side { flex: 1; min-width: 0; }
.d-box { background: var(--bg-card); border: 1px solid var(--border-light); border-radius: 12px; padding: 18px; }
.d-bh { display: flex; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 10px; }
.d-bt { margin: 0; font-size: 16px; font-weight: 600; color: var(--text-primary); }
.d-tbl { width: 100%; border-collapse: collapse; }
.d-tbl th { text-align: left; padding: 12px 8px; font-size: 13px; font-weight: 500; color: var(--text-secondary); border-bottom: 1px solid var(--border-light); }
.d-tbl td { padding: 12px 8px; font-size: 14px; color: var(--text-regular); border-bottom: 1px solid var(--border-light); overflow-wrap: anywhere; }
.d-tbl tr:last-child td { border: none; }
.d-bg { display: inline-block; white-space: nowrap; padding: 2px 8px; border-radius: 8px; font-size: 12px; }
.d-bw { background: var(--warning-light); color: var(--warning); }
.d-bd { background: var(--danger-light); color: var(--danger); }
.chart-message { padding: 48px 0; text-align: center; color: var(--text-secondary); font-size: 14px; }
.board-sources { color: var(--text-secondary); font-size: 13px; }
.board-sources p { max-width: 75ch; line-height: 1.8; margin: 12px 0; }
.d :deep(button:focus-visible), .d :deep(summary:focus-visible), .d :deep(input:focus-visible), .d :deep(select:focus-visible) { outline: 2px solid var(--primary); outline-offset: 3px; }
@media(max-width:1000px) { .d-metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
@media(max-width:760px) { .d-row:not(.d-metrics) { flex-direction: column; } }
@media(max-width:600px) { .workbench-actions { padding: 18px; } .d-c { padding-right: 0; } .d-tbl td, .d-tbl th { padding: 10px 4px; } }
@media(max-width:380px) { .d-metrics { grid-template-columns: minmax(0, 1fr); } }
</style>
