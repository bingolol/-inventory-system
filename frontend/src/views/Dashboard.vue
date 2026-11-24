<template>
  <div class="d" v-loading="loading">
    <header class="page-title-row">
      <div><h1 class="page-title">工作台</h1><p class="page-description">先处理待办，再查看经营情况。</p></div>
      <div class="d-quick" data-testid="workbench-quick">
        <el-button @click="router.push('/daily')">记一笔</el-button>
        <el-button type="primary" @click="router.push('/intake?upload=1')">上传资料</el-button>
      </div>
    </header>
    <el-alert v-if="loadErrors" type="warning" :closable="false" show-icon style="margin-bottom:12px;">
      <template #title>
        部分数据加载失败，<el-button type="primary" link @click="loadAll">点击重试</el-button>
      </template>
    </el-alert>
    <!-- 待办优先 -->
    <div style="margin-bottom:16px;"><DashboardTodo compact /></div>

    <div class="section-heading"><h2>经营概况</h2><span>金额单位：元</span></div>

    <!-- Row 1: 4 metrics -->
    <div class="d-row d-metrics">
      <div class="d-c">
        <div class="d-ct">
          <span class="d-cl">本月净利润</span>
          <span class="d-bdg" :class="profitLoss.net_profit > 0 ? 'd-bdg-su' : 'd-bdg-da'" v-if="profitLoss.net_profit !== null && profitLoss.net_profit !== 0">
            {{ profitLoss.net_profit > 0 ? '盈利' : '亏损' }}
          </span>
        </div>
        <div class="d-cv" data-field="net_profit" :style="{ color: profitLoss.net_profit === null ? 'var(--text-secondary)' : profitLoss.net_profit >= 0 ? 'var(--success)' : 'var(--danger)' }">{{ moneyText(profitLoss.net_profit) }}</div>
        <div class="d-divider"></div>
        <div class="d-ci"><span class="d-cil">收入</span><span class="d-civ" data-field="total_revenue">{{ moneyText(profitLoss.total_revenue) }}</span></div>
        <div class="d-ci"><span class="d-cil">成本</span><span class="d-civ" data-field="total_cost">{{ moneyText(profitLoss.total_cost) }}</span></div>
        <div class="d-ci"><span class="d-cil">费用</span><span class="d-civ" data-field="total_expenses">{{ moneyText(profitLoss.total_expenses) }}</span></div>
        <div class="d-ci"><span class="d-cil">毛利</span><span class="d-civ" data-field="gross_profit">{{ moneyText(profitLoss.gross_profit) }}</span></div>
        <div class="d-cp">{{ profitLoss.period }} · 金额取自利润表（申报口径）</div>
      </div>
      <div class="d-c">
        <div class="d-cl">别人欠我</div>
        <div class="d-cv" data-field="total_receivable" style="color:var(--primary);">{{ moneyText(receivable.total_receivable) }}</div>
        <div class="d-divider"></div>
        <div class="d-ci"><span class="d-cil">销售笔数<span class="d-csrc">（订单计数）</span></span><span class="d-civ">{{ countText(profitLoss.sale_count) }}</span></div>
        <div class="d-cp">金额取总账应收账款余额</div>
      </div>
      <div class="d-c">
        <div class="d-cl">我欠别人</div>
        <div class="d-cv" data-field="total_payable" style="color:var(--danger);">{{ moneyText(receivable.total_payable) }}</div>
        <div class="d-divider"></div>
        <div class="d-cp">金额取总账应付账款余额</div>
      </div>
      <div class="d-c">
        <div class="d-cl">库存资金</div>
        <div class="d-cv" style="color:var(--warning);">{{ moneyText(inventory.total_stock_value) }}</div>
        <div class="d-divider"></div>
        <div class="d-ci"><span class="d-cil">库存总量</span><span class="d-civ">{{ unitText(inventory.total_quantity, '件') }}</span></div>
        <div class="d-ci"><span class="d-cil">商品种类</span><span class="d-civ">{{ unitText(inventory.product_count, '种') }}</span></div>
        <div class="d-ci"><span class="d-cil">预警项</span><span class="d-civ" :style="{ color: inventory.low_stock_count > 0 ? 'var(--danger)' : 'var(--text-secondary)' }">{{ countText(inventory.low_stock_count) }}</span></div>
      </div>
    </div>


    <!-- Row 2 -->
    <div class="d-row" style="flex:1;">
      <div class="d-main">
        <div class="d-box">
          <div class="d-bh"><span class="d-bt">库存预警</span><el-button link type="primary" @click="router.push('/supply-chain')">查看全部</el-button></div>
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
          <div class="d-bh"><span class="d-bt">销售与采购趋势</span><span style="font-size:13px;color:var(--text-secondary);">近{{ trendDays }}天</span></div>
          <p v-if="errors.trend" class="chart-message">趋势数据加载失败，请点击页面上方重试。</p>
          <p v-else-if="!trendData.length" class="chart-message">{{ loading ? '正在加载趋势…' : '暂无趋势数据' }}</p>
          <v-chart v-else :option="trendOption" autoresize style="height:calc(100% - 28px);min-height:240px;" />
        </div>
      </div>
    </div>
    <DashboardFacts />
  </div>
</template>

<script setup>
import { computed } from 'vue'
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
.page-title-row { display: flex; align-items: center; justify-content: space-between; gap: 16px; flex-wrap: wrap; margin-bottom: 24px; }
h1 { margin: 0; }
.page-description { margin: 8px 0 0; color: var(--text-secondary); font-size: 14px; }
.section-heading { display: flex; align-items: baseline; justify-content: space-between; gap: 16px; margin: 28px 0 12px; }
.section-heading h2 { margin: 0; font-size: 18px; }
.section-heading span, .chart-message { color: var(--text-secondary); font-size: 14px; }
.chart-message { padding: 48px 0; text-align: center; }

.d-row { display: flex; gap: 16px; margin-bottom: 20px; }
.d-c { flex: 1; background: var(--bg-card); border: 1px solid var(--border-light); border-radius: 12px; padding: 22px; min-width: 0; display: flex; flex-direction: column; gap: 0; }
.d-ct { display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px; }
.d-cl { font-size: 15px; color: var(--text-secondary); font-weight: 600; margin-bottom: 12px; }
.d-bdg { font-size: 13px; padding: 2px 8px; border-radius: 8px; font-weight: 600; }
.d-bdg-su { background: var(--success-light); color: var(--success); }
.d-bdg-da { background: var(--danger-light); color: var(--danger); }
.d-cv { font-size: 28px; font-weight: 700; letter-spacing: -0.5px; line-height: 1.4; overflow-wrap: anywhere; margin-bottom: 0; font-family: var(--font-mono); }
.d-divider { height: 1px; background: var(--border-light); margin: 16px 0 10px; }
.d-ci { display: flex; justify-content: space-between; align-items: center; padding: 2px 0; font-size: 13px; line-height: 1.6; }
.d-cil { color: var(--text-secondary); }
.d-civ { font-weight: 600; color: var(--text-regular); font-family: var(--font-mono); }
.d-csrc { color: var(--text-placeholder); font-weight: 400; }
.d-cp { font-size: 13px; line-height: 1.7; color: var(--text-secondary); margin-top: 12px; }

.d-main { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 12px; }
.d-side { flex: 1; min-width: 0; }
.d-box { background: var(--bg-card); border: 1px solid var(--border-lighter); border-radius: 12px; padding: 16px; }
.d-bh { display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; }
.d-bt { font-size: 16px; font-weight: 600; color: var(--text-primary); }

/* 快捷操作 */
.d-quick { display: flex; gap: 8px; }

.d-tbl { width: 100%; border-collapse: collapse; }
.d-tbl th { text-align: left; padding: 12px 10px; font-size: 13px; font-weight: 600; color: var(--text-secondary); border-bottom: 1px solid var(--border-lighter); }
.d-tbl td { padding: 12px 10px; font-size: 13px; color: var(--text-regular); border-bottom: 1px solid var(--border-lighter); }
.d-tbl tr:last-child td { border: none; }
.d-tbl tr:hover td { background: var(--bg-hover); }

.d-bg { display: inline-block; white-space: nowrap; padding: 1px 8px; border-radius: 8px; font-size: 13px; font-weight: 500; }
.d-bw { background: var(--warning-light); color: var(--warning); }
.d-bd { background: var(--danger-light); color: var(--danger); }
.d-metrics { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); }
.d :deep(button:focus-visible), .d :deep(summary:focus-visible), .d :deep(input:focus-visible), .d :deep(select:focus-visible) { outline: 2px solid var(--primary); outline-offset: 3px; }
@media (max-width: 1200px) { .d-metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
@media (max-width: 760px) { .d-row:not(.d-metrics) { flex-direction: column; } .d-box { padding: 16px 12px; } }
@media (max-width: 480px) { .d-metrics { grid-template-columns: minmax(0, 1fr); } .d-c { padding: 18px; } .d-tbl td, .d-tbl th { padding: 10px 4px; overflow-wrap: anywhere; } }
</style>
