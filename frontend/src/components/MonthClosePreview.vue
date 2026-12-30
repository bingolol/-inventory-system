<template>
  <div class="month-close-preview">
    <div class="mcp-head">
      <span class="mcp-title">月结预检（只读）</span>
      <el-button link size="small" :loading="loading" @click="load">重新读取</el-button>
    </div>

    <el-alert v-if="error" type="error" :closable="false" show-icon class="mcp-alert">
      <template #title>{{ error }}</template>
      预检读取失败时无法判断能否月结，不能当作"没有问题"。
    </el-alert>

    <template v-else-if="preview">
      <div class="mcp-blocks">
        <div class="mcp-block">
          <span class="mcp-label">月结状态</span>
          <span class="mcp-value" :class="closedClass">{{ closedLabel }}</span>
          <span class="mcp-sub">{{ closedNote }}</span>
        </div>
        <div class="mcp-block">
          <span class="mcp-label">可执行状态</span>
          <span class="mcp-value" :class="preview.can_close ? 'ok' : 'bad'">
            {{ canCloseLabel }}
          </span>
          <span class="mcp-sub">执行前由后端重新校验，预检结果不当作授权凭据</span>
        </div>
        <div class="mcp-block">
          <span class="mcp-label">银行对账</span>
          <span class="mcp-value" :class="bankClass">{{ bankLabel }}</span>
          <span class="mcp-sub">{{ bankNote }}</span>
        </div>
        <div class="mcp-block">
          <span class="mcp-label">待核事项</span>
          <span class="mcp-value" :class="pendingTotal ? 'warn' : 'ok'">{{ pendingLabel }}</span>
          <span class="mcp-sub">月结完成 ≠ 资料已核清</span>
        </div>
      </div>

      <div v-if="preview.blockers && preview.blockers.length" class="mcp-section">
        <div class="mcp-section-title">阻断原因</div>
        <ul class="mcp-list">
          <li v-for="(blocker, index) in preview.blockers" :key="index" class="mcp-list-item">
            <span class="mcp-code">{{ blocker.code }}</span>
            <span>{{ blocker.message }}</span>
          </li>
        </ul>
      </div>

      <!-- 与报表页、助手同一份核对结果（四行分项，只读） -->
      <ReconciliationChecks :summary="preview.reconciliation" @refresh="load" />

      <div v-if="qualificationNote" class="mcp-section">
        <div class="mcp-section-title">所得税资格</div>
        <div class="mcp-hint">{{ qualificationNote }}</div>
      </div>

      <div class="mcp-section">
        <div class="mcp-section-title">银行对账明细</div>
        <div v-if="bankItems.length" class="mcp-bank">
          <div v-for="item in bankItems" :key="item.bank_account_id" class="mcp-bank-row">
            <span>{{ item.bank_name }}({{ item.account_number }})</span>
            <span :class="item.confirmed ? 'ok' : 'bad'">{{ bankItemLabel(item) }}</span>
          </div>
        </div>
        <div v-else class="mcp-hint">{{ bankNote }}</div>
      </div>

      <div class="mcp-section">
        <div class="mcp-section-title">待核事项（{{ pendingTotal }} 项）</div>
        <ul v-if="pendingItems.length" class="mcp-list">
          <li v-for="(item, index) in pendingItems" :key="index" class="mcp-list-item">
            <span class="mcp-source">{{ sourceLabel(item.source_type) }}</span>
            <span class="mcp-subject">{{ item.subject }}</span>
            <span class="mcp-amount">{{ formatPendingAmount(item.amount) }}</span>
            <el-button link type="primary" size="small" @click="go(item.route)">去处理</el-button>
            <div class="mcp-impact">{{ item.impact }}</div>
          </li>
        </ul>
        <div v-else class="mcp-hint">当前没有可识别的待核事项（未列出的资料不等于已核清）</div>
        <div v-if="pending.amount_unknown_count" class="mcp-hint">
          其中 {{ pending.amount_unknown_count }} 项金额未知，未按 0 计。
        </div>
      </div>

      <el-collapse v-if="pending.coverage_gaps && pending.coverage_gaps.length" class="mcp-gaps">
        <el-collapse-item :title="`本次未覆盖的核对范围（${pending.coverage_gaps.length} 项）`" name="gaps">
          <p class="mcp-hint mcp-gaps-note">这几项不在预检结果里。下次需要核对时，回对应业务原件，不能把未覆盖当成已核清。</p>
          <ul class="mcp-list">
            <li v-for="(gap, index) in pending.coverage_gaps" :key="index">{{ gap }}</li>
          </ul>
        </el-collapse-item>
      </el-collapse>

      <div class="mcp-note">{{ pending.note }}</div>
    </template>  </div>
</template>

<script setup>
import { computed,ref,watch,onBeforeUnmount } from 'vue'
import {createLedgerScope} from '../utils/ledgerScope'
import { useRouter } from 'vue-router'
import financeApi from '../api/finance'
import { useEnumsStore } from '../stores/enums'
import ReconciliationChecks from './ReconciliationChecks.vue'

const props = defineProps({
  period: { type: String, default: '' },
})
// 每次读数成功都通知父页面，让顶部汇总卡片与面板保持同一份预检结果
const emit = defineEmits(['loaded'])

const router = useRouter()
const preview = ref(null)
const loading = ref(false)
const error = ref('')
// 防串期：每次请求递增序号，晚到的旧响应直接丢弃，不覆盖新期间的读数
let requestSeq=0
const authority=createLedgerScope()
onBeforeUnmount(()=>{requestSeq++})

const enumsStore = useEnumsStore()

// 银行对账状态词只从 /api/enums 取（值集与标签唯一出处 backend/enums.py），
// 前端不抄第二份状态清单；取不到时显示原值而不是猜一个中文词。
function bankStateLabel(state) {
  if (!state) return '状态未知'
  return enumsStore.getLabel('bank_reconciliation_state', state) || state
}

const SOURCE_LABELS = {
  invoice_intake: '待处理原件',
  project_cost_entry: '项目成本',
  personal_advance_repayment: '待分配偿还',
  bank_reconciliation: '银行对账',
}

const bank = computed(() => preview.value?.bank_reconciliation || {})
const pending = computed(() => preview.value?.pending_items || {})
const pendingItems = computed(() => pending.value.items || [])
const pendingTotal=computed(()=>pending.value.total??null)
const bankItems = computed(() => bank.value.items || [])

const closedLabel = computed(() => preview.value?.closed_state?.label || '月结状态未知')
const closedNote = computed(() => preview.value?.closed_state?.note || '')
const closedClass = computed(() => (preview.value?.closed_state?.closed ? 'ok' : 'warn'))

const canCloseLabel = computed(() => (preview.value?.can_close ? '可执行' : '存在阻断'))

const bankLabel = computed(() => bankStateLabel(bank.value.state))
const bankNote = computed(() => bank.value.note || '')
const bankClass = computed(() => {
  if (bank.value.state === 'confirmed') return 'ok'
  if (bank.value.state === 'unconfirmed' || bank.value.state === 'unavailable') return 'bad'
  return 'warn'
})

const pendingLabel=computed(()=>pendingTotal.value===null?'待核':`${pendingTotal.value} 项`)
const qualificationNote = computed(() => preview.value?.qualification?.note || '')

function bankItemLabel(item) {
  return bankStateLabel(item.state)
}

function sourceLabel(sourceType) {
  return SOURCE_LABELS[sourceType] || sourceType
}

function formatPendingAmount(amount) {
  // 金额未知必须显示"金额未知"，不能显示 0（0 是金额值，不是"不知道"）
  if (amount === null || amount === undefined) return '金额未知'
  return `¥${Number(amount).toFixed(2)}`
}

function go(route) {
  if (route) router.push(route)
}

async function load() {
  if(!props.period){
    ++requestSeq;preview.value=null;loading.value=false;error.value='';emit('loaded',null)
    return null
  }
  const seq=++requestSeq,scope=authority.capture(),period=props.period
  preview.value=null;emit('loaded',null)
  if(!scope.verified){loading.value=false;error.value='当前账本授权待核，不能读取月结';return null}
  loading.value=true
  try {
    const data = await financeApi.monthClosePreview(period,scope.api)
    if(seq!==requestSeq||!authority.same(scope)||props.period!==period)return  // 旧请求晚到：丢弃
    if(!data||data.period!==period||String(data.account_id)!==scope.api._boundAccountId)throw Error('月结预检与实际所选账套或属期不匹配')
    preview.value=data
    error.value = ''
    emit('loaded',preview.value)
    return preview.value
  } catch (e) {
    if(seq!==requestSeq||!authority.same(scope)||props.period!==period)return
    preview.value = null
    emit('loaded',null)
    error.value = e?.response?.data?.error?.message || e?.message || '月结预检读取失败'
  } finally {
    if(seq===requestSeq&&authority.same(scope))loading.value=false
  }
}

watch([()=>props.period,authority.key],load,{immediate:true,flush:'sync'})

defineExpose({ refresh: load })
</script>

<style scoped>
.month-close-preview { border:1px solid var(--border-lighter); border-radius:12px; padding:16px; background:var(--bg-elevated); }
.mcp-head { display:flex; align-items:center; justify-content:space-between; margin-bottom:12px; }
.mcp-title { font-size:14px; font-weight:600; color:var(--text-primary); }
.mcp-alert { margin-bottom:12px; }
.mcp-blocks { display:grid; grid-template-columns:repeat(4,1fr); gap:12px; margin-bottom:16px; }
.mcp-block { background:var(--bg-card); border-radius:8px; padding:12px; display:flex; flex-direction:column; gap:4px; }
.mcp-label { font-size:11px; color:var(--text-secondary); }
.mcp-value { font-size:15px; font-weight:700; }
.mcp-value.ok { color:var(--success); }
.mcp-value.bad { color:var(--danger); }
.mcp-value.warn { color:var(--warning); }
.mcp-sub { font-size:11px; color:var(--text-secondary); line-height:1.5; }
.mcp-section { margin-bottom:14px; }
.mcp-section-title { font-size:13px; font-weight:600; margin-bottom:8px; color:var(--text-primary); }
.mcp-list { margin:0; padding-left:18px; display:flex; flex-direction:column; gap:6px; }
.mcp-list-item { font-size:12px; color:var(--text-regular); line-height:1.6; }
.mcp-code { font-family:var(--font-mono); color:var(--text-secondary); margin-right:6px; }
.mcp-source { display:inline-block; min-width:74px; color:var(--text-secondary); }
.mcp-subject { margin-right:8px; }
.mcp-amount { font-family:var(--font-mono); margin-right:8px; }
.mcp-impact { color:var(--text-secondary); font-size:11px; }
.mcp-bank { display:flex; flex-direction:column; gap:6px; }
.mcp-bank-row { display:flex; justify-content:space-between; font-size:12px; }
.mcp-bank-row .ok { color:var(--success); }
.mcp-bank-row .bad { color:var(--danger); }
.mcp-hint { font-size:12px; color:var(--text-secondary); line-height:1.6; }
.mcp-note { font-size:12px; color:var(--text-secondary); line-height:1.55; margin-top:8px; }
.mcp-gaps-note { margin: 3px 0 7px; }
</style>