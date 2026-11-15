<template>
  <div v-if="visible" class="recurring-gaps">
    <div class="rg-head">
      <span class="rg-title">周期费用漏录提示（{{ period }}）</span>
      <el-button link size="small" @click="load" :loading="loading">重新读取</el-button>
    </div>
    <el-alert v-if="error" type="error" :closable="false" show-icon>
      <template #title>{{ error }}</template>
      读取失败时无法判断本月是否有漏录，不能当作"没有漏录"。
    </el-alert>
    <template v-else>
      <ul v-if="pending.length" class="rg-list">
        <li v-for="item in pending" :key="item.plan_id" class="rg-item">
          <span class="rg-cat">{{ item.category }}</span>
          <span class="rg-kind">{{ item.amount_kind_label }}</span>
          <span class="rg-amount">{{ formatAmount(item.amount) }}</span>
          <span class="rg-impact">{{ item.impact }}</span>
          <span class="rg-actions">
            <el-button link type="primary" size="small" @click="goExpense">去登记费用</el-button>
            <el-button link size="small" @click="mark(item, 'not_applicable')">本月不适用</el-button>
            <el-button link size="small" @click="mark(item, 'missing')">本月确认未发生</el-button>
          </span>
        </li>
      </ul>
      <div v-else class="rg-hint">本月已登记的周期费用计划均已落实，或没有需要检查的计划。</div>
      <div class="rg-note">{{ note }}</div>
    </template>  </div>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import expensesApi from '../api/expenses'
import { handleError } from '../utils/errorHandler'

const props = defineProps({
  period: { type: String, default: '' },
})

const router = useRouter()
const data = ref(null)
const loading = ref(false)
const error = ref('')
// 防串期：旧请求晚到直接丢弃
let requestSeq = 0

const pending = computed(() => (data.value?.items || []).filter(i => i.state === 'pending'))
const note = computed(() => data.value?.coverage_note || '')
const visible = computed(() => !!props.period)

function formatAmount(amount) {
  // 金额未知显示"金额未知"，不显示 0
  if (amount === null || amount === undefined) return '金额未知'
  return `¥${Number(amount).toFixed(2)}`
}

function goExpense() {
  router.push('/expenses')
}

async function mark(item, state) {
  try {
    await expensesApi.markRecurringPeriod({
      plan_id: item.plan_id, period: props.period, state, notes: '',
    })
    ElMessage.success(state === 'not_applicable' ? '已标记本月不适用' : '已标记本月确认未发生')
    await load()
  } catch (e) {
    handleError(e, { defaultMsg: '标记失败' })
  }
}

async function load() {
  if (!props.period) { data.value = null; return }
  const seq = ++requestSeq
  loading.value = true
  try {
    const result = await expensesApi.getRecurringGaps(props.period)
    if (seq !== requestSeq) return
    data.value = result ?? null
    error.value = ''
  } catch (e) {
    if (seq !== requestSeq) return
    data.value = null
    error.value = e?.response?.data?.error?.message || e?.message || '周期费用计划读取失败'
  } finally {
    if (seq === requestSeq) loading.value = false
  }
}

watch(() => props.period, load, { immediate: true })

defineExpose({ refresh: load })
</script>

<style scoped>
.recurring-gaps { border:1px solid var(--border-lighter); border-radius:12px; padding:14px; background:var(--bg-elevated); }
.rg-head { display:flex; align-items:center; justify-content:space-between; margin-bottom:10px; }
.rg-title { font-size:13px; font-weight:600; color:var(--text-primary); }
.rg-list { margin:0; padding:0; list-style:none; display:flex; flex-direction:column; gap:8px; }
.rg-item { display:flex; flex-wrap:wrap; align-items:center; gap:8px; font-size:12px; color:var(--text-regular); }
.rg-cat { font-weight:600; color:var(--text-primary); }
.rg-kind { color:var(--text-secondary); }
.rg-amount { font-family:var(--font-mono); }
.rg-impact { flex-basis:100%; color:var(--text-secondary); font-size:11px; }
.rg-actions { display:flex; gap:6px; }
.rg-hint { font-size:12px; color:var(--text-secondary); }
.rg-note { margin-top:8px; font-size:11px; color:var(--text-placeholder); line-height:1.6; }
</style>