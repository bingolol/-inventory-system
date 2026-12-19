<template>
  <div class="d" v-loading="!desktopVisuals && loading">
    <header v-if="desktopVisuals" class="workbench-hero">
      <div class="workbench-intro">
        <p class="workbench-tag"><span aria-hidden="true"></span> 日常经营</p>
        <h1 class="page-title">工作台</h1>
        <p class="workbench-lede">记录今天的生意，看看还有什么需要处理。</p>
      </div>
      <div class="workbench-plate" aria-hidden="true">
        <!-- 暗纸上直接去除印刷外沿的亮底，内部浅羽毛仍使用原像素。 -->
        <svg class="workbench-paper-matte" width="0" height="0" focusable="false" aria-hidden="true">
          <defs>
            <filter id="workbench-paper-key" color-interpolation-filters="sRGB" x="-8%" y="-8%" width="116%" height="116%">
              <feColorMatrix values="1 0 0 0 0  0 1 0 0 0  0 0 1 0 0  -11 -11 -11 0 30" />
              <feComposite in2="SourceAlpha" operator="in" />
            </filter>
          </defs>
        </svg>
        <img class="workbench-brand-icon" src="/inventory-magpie.png" alt="" width="152" height="152" />
        <img class="workbench-brand-core" src="/inventory-magpie.png" alt="" width="152" height="152" />
      </div>
    </header>
    <header v-else class="page-title-row">
      <div><h1 class="page-title">工作台</h1></div>
      <div class="d-quick" data-testid="workbench-quick">
        <el-button @click="router.push('/intake?upload=1')">上传资料</el-button>
        <el-button type="primary" @click="router.push('/daily')">记一笔</el-button>
      </div>
    </header>
    <el-alert v-if="loadErrors" type="warning" :closable="false" show-icon :class="{ 'workbench-alert': desktopVisuals }" :style="desktopVisuals ? undefined : { marginBottom: '12px' }">
      <template #title>
        部分数据加载失败，<el-button type="primary" link @click="loadAll">点击重试</el-button>
      </template>
    </el-alert>
    <section v-if="desktopVisuals" class="workbench-next" aria-label="下一步" data-testid="workbench-next">
      <h2>下一步</h2>
      <div v-if="nextTodo" class="workbench-next-action">
        <div><strong>{{ nextTodo.title }}</strong><p>{{ nextTodo.reason }}</p></div>
        <el-button type="primary" @click="router.push(nextTodo.route)">{{ nextTodo.action }}</el-button>
      </div>
      <div v-else-if="nextFact" class="workbench-next-action">
        <div><strong>{{ nextFact.title }}</strong><p>{{ nextFact.description }}</p></div>
        <el-button type="primary" @click="factsPanel?.openPendingFact(nextFact.key)">核对这条记录</el-button>
      </div>
      <div v-else-if="actionsEmpty" class="workbench-next-action">
        <div><strong>暂无待办理事项</strong><p>有采购、销售或费用时，先进入日常记账选择业务。</p></div>
        <el-button type="primary" @click="router.push('/daily')">记一笔</el-button>
      </div>
      <div v-else-if="actionsError" class="workbench-next-action">
        <div><strong>尚不能判断是否有待办</strong><p>下方有读取失败的具体事项和重新读取入口。</p></div>
        <a class="workbench-todos-link" href="#workbench-todo-list">查看读取状态</a>
      </div>
      <div v-else-if="actionsPending" class="workbench-next-action" role="status">
        <div><strong>正在检查当前账本的待办</strong><p>读取结束后才显示需要处理的事项。</p></div>
      </div>
      <div v-else class="workbench-next-action">
        <div><strong>现在有事项在处理或等待核对</strong><p>请到清单查看当前状态，不要重复提交。</p></div>
        <a class="workbench-todos-link" href="#workbench-todo-list">查看待办</a>
      </div>
      <div class="d-quick workbench-shortcuts" data-testid="workbench-quick">
        <el-button v-if="!actionsEmpty" link type="primary" @click="router.push('/daily')">记一笔</el-button>
        <el-button link type="primary" @click="router.push('/intake?upload=1')">上传资料</el-button>
        <el-button link type="primary" @click="router.push('/intake')">打开收件箱</el-button>
      </div>
    </section>
    <div v-if="desktopVisuals" class="desk-heading">
      <h2><span class="desk-index" aria-hidden="true">01</span> 经营概况</h2>
      <p class="overview-caption">{{ profitLoss.period }} · 金额单位：元</p>
    </div>
    <div v-else class="overview-caption">{{ profitLoss.period }} · 金额单位：元</div>

    <!-- Row 1: 4 metrics -->
    <div class="d-metrics" :class="desktopVisuals ? 'workbench-section' : 'd-row'" :aria-busy="desktopVisuals && loading ? true : undefined">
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


    <section id="workbench-todo-list" class="workbench-actions" aria-label="需要你处理">
      <div v-if="desktopVisuals" class="desk-heading">
        <h2><span class="desk-index" aria-hidden="true">02</span> 需要你处理</h2>
      </div>
      <h2 v-else>需要你处理</h2>
      <p v-if="actionsEmpty" class="actions-empty">当前没有需要处理的事项。</p>
      <DashboardTodo compact workbench @state="actionStates.todos = $event">
        <DashboardFacts ref="factsPanel" workbench @state="actionStates.facts = $event" />
      </DashboardTodo>
    </section>

    <!-- 库存与经营趋势 -->
    <div class="d-row" :style="desktopVisuals ? undefined : { flex: 1 }">
      <div class="d-main">
        <div class="d-box">
          <div class="d-bh"><div><h2 class="d-bt">库存情况</h2><p class="stock-context">{{ unitText(inventory.total_quantity, '件') }} · {{ unitText(inventory.product_count, '种商品') }} · {{ countText(inventory.low_stock_count) }} 项提醒</p></div><el-button link type="primary" @click="router.push('/supply-chain')">查看全部</el-button></div>
          <table class="d-tbl" v-if="alertList.length">
            <tr><th>商品</th><th>编码</th><th :class="{ 'stock-quantity': desktopVisuals }" :style="desktopVisuals ? undefined : { width: '60px' }">库存</th><th :class="{ 'stock-state': desktopVisuals }" :style="desktopVisuals ? undefined : { width: '110px' }">状态</th></tr>
            <tr v-for="a in alertList.slice(0,5)" :key="a.product_id">
              <td :class="{ 'stock-product': desktopVisuals }" :style="desktopVisuals ? undefined : { fontWeight: 500 }">{{ a.product_name }}</td>
              <td :class="{ 'stock-sku': desktopVisuals }" :style="desktopVisuals ? undefined : { color: 'var(--text-placeholder)' }">{{ a.product_sku }}</td>
              <td :class="desktopVisuals ? ['stock-quantity', a.quantity < 0 ? 'stock-negative' : 'stock-low'] : null" :style="desktopVisuals ? undefined : { color: a.quantity < 0 ? 'var(--danger)' : 'var(--warning)', fontWeight: 600 }">{{ a.quantity }}</td>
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
          <div class="d-bh"><h2 class="d-bt">销售与采购</h2><span :class="{ 'trend-period': desktopVisuals }" :style="desktopVisuals ? undefined : { fontSize: '13px', color: 'var(--text-secondary)' }">近{{ trendDays }}天</span></div>
          <p v-if="errors.trend" class="chart-message">趋势数据加载失败，请点击页面上方重试。</p>
          <p v-else-if="!trendData.length" class="chart-message">{{ loading ? '正在加载趋势…' : '暂无趋势数据' }}</p>
          <v-chart v-else :option="trendOption" autoresize :class="{ 'trend-chart': desktopVisuals }" :style="desktopVisuals ? undefined : { height: '240px' }" />
        </div>
      </div>
    </div>
    <details class="board-sources">
      <summary>查看统计口径与来源</summary>
      <dl>
        <div><dt>本月利润</dt><dd>{{ profitLoss.period }} 利润表</dd></div>
        <div><dt>待收、待付款</dt><dd>账内应收账款、应付账款余额</dd></div>
        <div><dt>库存占用</dt><dd>现有库存成本</dd></div>
        <div><dt>销售笔数</dt><dd>已完成的销售订单</dd></div>
        <div><dt>待办与状态</dt><dd>只反映系统内已登记的记录</dd></div>
      </dl>
    </details>
  </div>
</template>

<script setup>
import { computed, onScopeDispose, reactive, ref } from 'vue'
import { useDesktopVisuals } from '../composables/useDesktopVisuals'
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
const desktopVisuals = useDesktopVisuals()
const factsPanel = ref(null)
const actionStates = reactive({ todos: null, facts: null })
const actionsEmpty = computed(() => Object.values(actionStates).every(state => state && !state.loading && !state.error && state.count === 0))
const actionsError = computed(() => Object.values(actionStates).some(state => state?.error))
const actionsPending = computed(() => Object.values(actionStates).some(state => !state || state.loading))
const nextTodo = computed(() => (actionsPending.value || actionStates.todos?.error ? null : actionStates.todos?.primary))
const nextFact = computed(() => (actionsPending.value || actionsError.value ? null : actionStates.facts?.primary))

const { loading, profitLoss, inventory, receivable, alerts, trendData, trendDays, errors, loadErrors, loadAll } = useDashboardData()

// 预警列表的成功值：status=success 时 data 才是合法数组；其余状态一律空（模板按状态分支）
const alertList = computed(() => (alerts.status.value === 'success' ? alerts.data.value : []))

// null 表示这个字段没取到数（请求失败或响应缺键），不能折叠成 0/0.00 冒充真实数据。
// 加载中与失败要分开；桌面只保持各区取数提示，不用总遮罩盖住已可操作的区域。
// 三种状态与文案统一由 utils/metricText 定义，两个看板共用同一份（#355）。
const moneyText = (value) => moneyOf(value, loading.value)
const countText = (value) => metricText(value, loading.value)
// 数值字段的占位与金额同型（#338）；单位（件/种）只在有真实数值时跟着显示
const unitText = (value, unit) => unitOf(value, unit, loading.value)

const darkMedia = window.matchMedia?.('(prefers-color-scheme: dark)')
const chartDark = ref(Boolean(darkMedia?.matches))
const syncChartTheme = (event) => { chartDark.value = event.matches }
darkMedia?.addEventListener('change', syncChartTheme)
onScopeDispose(() => darkMedia?.removeEventListener('change', syncChartTheme))

const trendOption = computed(() => {
  const d = trendData.value
  if (!d?.length) return {}
  const palette = chartDark.value
    ? { ink: '#ccc3b2', line: '#514d49', sales: '#a9bbff', purchases: '#e6b979', paper: '#262526' }
    : { ink: '#60574a', line: '#ddd4c0', sales: '#2148b8', purchases: '#895313', paper: '#fffcf4' }
  const applied = desktopVisuals.value ? palette : { ink: '#67645f', line: '#e8e4dc', sales: '#d97757', purchases: '#9c87f5' }
  const tooltipTheme = desktopVisuals.value
    ? { backgroundColor: palette.paper, borderColor: palette.line, textStyle: { color: palette.ink } }
    : {}
  return {
    legend: { top: 0, textStyle: { color: applied.ink, fontSize: 12 } },
    tooltip: { trigger: 'axis', ...tooltipTheme, formatter: (p) => `<b>${d[p[0].dataIndex]?.date || ''}</b><br/>${p.map(x => x.marker + ' ' + x.seriesName + ': ¥' + Number(x.value).toLocaleString()).join('<br/>')}` },
    grid: { left: 12, right: 16, top: 24, bottom: 12, containLabel: true },
    xAxis: { type: 'category', data: d.map(v => { const x = v.date?.split('-'); return x?.length >= 3 ? `${x[1]}/${x[2]}` : v.date }), axisLabel: { fontSize: 12, color: applied.ink }, axisLine: { lineStyle: { color: applied.line } } },
    yAxis: { type: 'value', splitLine: { lineStyle: { color: applied.line } }, axisLabel: { fontSize: 12, color: applied.ink } },
    series: [
      { name: '销售', type: 'line', itemStyle: { color: applied.sales }, smooth: true, data: d.map(v => v.sale_amount ?? 0), lineStyle: { color: applied.sales, width: 2 }, areaStyle: desktopVisuals.value ? { color: applied.sales, opacity: 0.06 } : { color: 'rgba(217,119,87,0.08)' }, symbol: 'none' },
      { name: '采购', type: 'line', itemStyle: { color: applied.purchases }, smooth: true, data: d.map(v => v.purchase_amount ?? 0), lineStyle: { color: applied.purchases, width: 2, ...(desktopVisuals.value ? { type: 'dashed' } : {}) }, areaStyle: desktopVisuals.value ? { color: applied.purchases, opacity: 0.06 } : { color: 'rgba(156,135,245,0.08)' }, symbol: 'none' }
    ]
  }
})

useAccountAwareData(loadAll)
</script>

<style scoped>
@media not all and (min-width: 761px) and (hover: hover) and (pointer: fine) {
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
}

@media (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .d { min-width: 0; width: 100%; max-width: 1440px; margin-inline: auto; }
  .workbench-hero {
    position: relative;
    isolation: isolate;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    min-height: 206px;
    padding: 22px 32px;
    overflow: hidden;
    border: 1px solid var(--paper-edge);
    border-radius: var(--radius-md);
    background: var(--paper-sheet);
    box-shadow: var(--paper-imprint);
    margin-bottom: 24px;
  }
  .workbench-hero::before {
    position: absolute;
    content: '';
    pointer-events: none;
    z-index: -1;
    inset: 7px;
    border: 1px dashed var(--paper-edge);
    border-radius: var(--radius-xs);
  }
  .workbench-intro { position: relative; z-index: 1; min-width: 0; }
  .workbench-tag {
    display: inline-flex;
    gap: 6px;
    align-items: center;
    padding: 2px 9px 2px 11px;
    clip-path: polygon(7px 0, 100% 0, 100% 100%, 7px 100%, 0 50%);
    border-radius: 0 3px 3px 0;
    background: var(--action-fill);
    color: var(--action-contrast);
    font-size: 11px;
    font-weight: 700;
    letter-spacing: .12em;
  }
  .workbench-tag span { width: 5px; height: 5px; border: 1px solid currentColor; border-radius: 50%; }
  .workbench-hero .page-title { margin: 5px 0 2px; color: var(--text-primary); font-size: clamp(30px, 3vw, 46px); line-height: 1.22; letter-spacing: .04em; }
  .workbench-lede { color: var(--text-secondary); font-size: 14px; margin: 0; }
  /* 只保留原剪报的纸墨纹理，外侧纸面不叠加点阵。 */
  .workbench-plate {
    position: relative;
    display: grid;
    place-items: center;
    width: 250px;
    align-self: stretch;
    flex: none;
    margin: -16px -10px -16px 0;
  }
  .workbench-brand-icon, .workbench-brand-core {
    grid-area: 1 / 1;
    position: relative;
    display: block;
    width: 176px;
    height: 176px;
    object-fit: contain;
    transform: rotate(-5deg);
    mix-blend-mode: multiply;
  }
  .workbench-brand-core { display: none; }
  .workbench-paper-matte { position: absolute; overflow: hidden; pointer-events: none; }
  @media (prefers-color-scheme: dark) {
    .workbench-brand-icon {
      mix-blend-mode: normal;
      filter: url(#workbench-paper-key);
    }
    .workbench-brand-core {
      display: block;
      mix-blend-mode: normal;
      clip-path: inset(11.5% 11% 13% 10%);
    }
  }
  .d-quick { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 14px; }
  .d-quick :deep(.el-button) { min-height: 40px; margin: 0; }
  .workbench-alert { margin-bottom: 16px; }
  .workbench-section, .workbench-actions { margin-bottom: 24px; }
  .desk-heading { display: flex; justify-content: space-between; align-items: baseline; gap: 8px 16px; flex-wrap: wrap; margin-bottom: 10px; }
  .desk-heading h2 { margin: 0; color: var(--text-primary); font-size: 19px; font-weight: 700; }
  .desk-index { border-bottom: 1px solid var(--primary); padding: 0 0 2px; margin-right: 6px; color: var(--primary); font: 700 12px var(--font-mono); letter-spacing: .06em; }
  .overview-caption, .trend-period { color: var(--text-secondary); font-size: 13px; }
  .d-metrics {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    border: 1px solid var(--border-color);
    border-radius: var(--radius-md);
    overflow: hidden;
    background: var(--bg-card);
  }
  .d-c { min-width: 0; padding: 14px 16px 16px; border-right: 1px dashed var(--border-color); }
  .d-c:last-child { border-right: 0; }
  .d-c:first-child { background: var(--paper-metric); box-shadow: inset 0 3px 0 var(--action-fill); }
  .d-ct { display: flex; justify-content: space-between; align-items: baseline; gap: 4px; flex-wrap: wrap; }
  .d-cl { font-size: 14px; color: var(--text-secondary); font-weight: 600; margin-bottom: 4px; }
  .d-bdg { font-size: 12px; padding: 1px 6px; border-radius: 4px; font-weight: 600; }
}

.d-bdg-su { background: var(--success-light); color: var(--success); }

.d-bdg-da { background: var(--danger-light); color: var(--danger); }

@media not all and (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .d-cv { color: var(--text-primary); font-size: 26px; line-height: 1.4; font-variant-numeric: tabular-nums; font-weight: 600; overflow-wrap: anywhere; }
  .d-ci { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; padding: 3px 0; font-size: 13px; }
}

@media (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .d-cv { color: var(--text-primary); font-size: clamp(20px, 2.15vw, 32px); line-height: 1.35; font-variant-numeric: tabular-nums; font-weight: 700; overflow-wrap: anywhere; }
  .d-ci { display: flex; justify-content: space-between; align-items: center; gap: 3px 10px; flex-wrap: wrap; padding: 3px 0; font-size: 13px; }
}

.d-cil { color: var(--text-secondary); }

.d-civ { font-weight: 500; color: var(--text-regular); font-variant-numeric: tabular-nums; }

@media not all and (min-width: 761px) and (hover: hover) and (pointer: fine) {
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
}

@media (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .d-cp { font-size: 13px; line-height: 1.6; color: var(--text-secondary); margin-top: 6px; }
  .metric-detail { margin-top: 6px; font-size: 13px; color: var(--text-secondary); }
  .metric-detail summary, .board-sources summary { cursor: pointer; width: fit-content; color: var(--primary); min-height: 24px; }
  .workbench-actions { background: var(--bg-card); border: 1px solid var(--border-color); border-radius: var(--radius-md); padding: 15px 18px; }
  .actions-empty, .stock-context { font-size: 13px; color: var(--text-secondary); margin: 5px 0 0; }
  .d-row { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 16px; margin-bottom: 14px; }
  .d-main, .d-side { min-width: 0; }
  .d-box { height: 100%; background: var(--bg-card); border: 1px solid var(--border-color); border-radius: var(--radius-md); padding: 14px 16px; }
  .d-bh { display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 8px; }
  .d-bt { margin: 0; font-size: 16px; font-weight: 700; color: var(--text-primary); }
}

.d-tbl { width: 100%; border-collapse: collapse; }

@media not all and (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .d-tbl th { text-align: left; padding: 12px 8px; font-size: 13px; font-weight: 500; color: var(--text-secondary); border-bottom: 1px solid var(--border-light); }
  .d-tbl td { padding: 12px 8px; font-size: 14px; color: var(--text-regular); border-bottom: 1px solid var(--border-light); overflow-wrap: anywhere; }
}

@media (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .d-tbl th { text-align: left; padding: 9px 7px; font-size: 13px; font-weight: 600; color: var(--text-secondary); border-bottom: 1px solid var(--border-color); }
  .d-tbl td { padding: 10px 7px; font-size: 14px; color: var(--text-regular); border-bottom: 1px solid var(--border-light); overflow-wrap: anywhere; }
}

.d-tbl tr:last-child td { border: none; }

@media not all and (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .d-bg { display: inline-block; white-space: nowrap; padding: 2px 8px; border-radius: 8px; font-size: 12px; }
}

@media (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .stock-quantity { width: 56px; font-variant-numeric: tabular-nums; font-weight: 700; }
  .stock-state { width: 104px; }
  .stock-product { font-weight: 600; }
  .d-tbl .stock-sku, .stock-message { color: var(--text-secondary); }
  .stock-message { padding: 18px 0; text-align: center; font-size: 13px; }
  .d-tbl .stock-negative, .stock-negative { color: var(--danger); }
  .d-tbl .stock-low { color: var(--warning); }
  .d-bg { display: inline-block; white-space: nowrap; padding: 2px 6px; border-radius: 4px; font-size: 12px; }
}

.d-bw { background: var(--warning-light); color: var(--warning); }

.d-bd { background: var(--danger-light); color: var(--danger); }

@media not all and (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .chart-message { padding: 48px 0; text-align: center; color: var(--text-secondary); font-size: 14px; }
}

@media (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .chart-message { padding: 36px 0; text-align: center; color: var(--text-secondary); font-size: 14px; }
  .trend-chart { height: 216px; }
}

.board-sources { color: var(--text-secondary); font-size: 13px; }
.board-sources dl { margin: var(--spacing-2) 0; max-inline-size: 62ch; }
.board-sources dl div {
  display: grid;
  grid-template-columns: 7em minmax(0, 1fr);
  gap: var(--spacing-2);
  border-block-start: 1px solid var(--border-lighter);
  padding-block: 4px;
  line-height: 1.5;
}
.board-sources dt { font-weight: 600; }
.board-sources dd { margin: 0; overflow-wrap: anywhere; }

@media not all and (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .d :deep(button:focus-visible), .d :deep(summary:focus-visible), .d :deep(input:focus-visible), .d :deep(select:focus-visible) { outline: 2px solid var(--primary); outline-offset: 3px; }
  @media(max-width:1000px) { .d-metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  @media(max-width:760px) { .d-row:not(.d-metrics) { flex-direction: column; } }
  @media(max-width:600px) { .workbench-actions { padding: 18px; } .d-c { padding-right: 0; } .d-tbl td, .d-tbl th { padding: 10px 4px; } }
  @media(max-width:380px) { .d-metrics { grid-template-columns: minmax(0, 1fr); } }
}

@media (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .d :deep(:is(button, summary, input, select):focus-visible) { outline: 2px solid var(--primary); outline-offset: 3px; }
  /* 电脑版工作台把可读的概况与趋势带回首屏，不缩小主要操作。 */
  @media (min-width: 1024px) and (hover: hover) and (pointer: fine) {
    .workbench-hero {
      min-block-size: 174px;
      padding-block: var(--spacing-4);
      margin-block-end: var(--spacing-5);
    }

    .workbench-plate {
      inline-size: clamp(210px, 18vw, 260px);
      margin-block: calc(-1 * var(--spacing-3));
    }

    .workbench-brand-icon,
    .workbench-brand-core {
      inline-size: clamp(138px, 12vw, 168px);
      block-size: clamp(138px, 12vw, 168px);
    }

    .workbench-section,
    .workbench-actions {
      margin-block-end: var(--spacing-4);
    }

    .workbench-actions {
      padding-block: var(--spacing-3);
    }

    .d-row {
      grid-template-columns: minmax(0, .88fr) minmax(0, 1.12fr);
    }
  }
  @media (max-width: 1080px) {
    .d-metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .d-c:nth-child(2) { border-right: 0; }
    .d-c:nth-child(-n+2) { border-bottom: 1px dashed var(--border-color); }
  }
}
@media (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .workbench-next { margin-bottom: var(--spacing-4); }
  .workbench-next h2 { margin: 0 0 var(--spacing-2); font-size: 19px; }
  .workbench-next-action {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: var(--spacing-3);
    padding: var(--spacing-3);
    background: var(--primary-lighter);
    border: 1px solid var(--border-light);
    border-inline-start: var(--spacing-1) solid var(--action-fill);
    border-radius: var(--radius-md);
  }
  .workbench-next-action strong { font-size: 16px; }
  .workbench-next-action p { margin: var(--spacing-1) 0 0; color: var(--text-secondary); }
  .workbench-next .workbench-shortcuts { margin-top: var(--spacing-2); }
  .workbench-todos-link { color: var(--primary); }
  .workbench-todos-link:focus-visible { outline: 2px solid var(--primary); outline-offset: 2px; }
  .workbench-hero { min-block-size: 0; margin-block-end: var(--spacing-4); }
}
</style>
