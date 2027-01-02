<template>
  <div>
    <StatCards :items="[
      { label: '月结期间', value: period, color: 'primary' },
      { label: '月结状态', value: closedLabel, color: closedColor },
      { label: '可执行状态', value: canCloseLabel, color: canCloseColor },
      { label: '更正方式', value: '凭证锁定，冲红重结', valueClass: 'is-small' }
    ]" />

    <el-card shadow="never">
      <template #header>
        <PageHeader title="期末处理" description="先看同一期预检里的阻断和待核。执行会生成凭证并锁定期间，不是单纯跑一次查询。">
          <template #actions>
            <el-date-picker v-model="period" type="month" value-format="YYYY-MM" style="width:160px;" placeholder="选择月份" />
            <el-button type="danger" @click="handleMonthClose(false)" :disabled="!ordinaryAllowed" :loading="monthClosing">执行月结</el-button>
          </template>
        </PageHeader>
      </template>

      <MonthClosePreview ref="previewRef" :period="period" class="preview-box" @loaded="syncCards" />

      <section v-if="verifiedPreview?.closed_state?.closed===true" class="info-box">
        <h3>已结期间 · 核对原次后才允许重结</h3>
        <p>普通已关状态仅供读取。强制重结不是日常重复点击；先核对下面真实已过账原结转凭证与依据，实际已报或来源待核的期间不能据页面重开。</p>
        <el-alert v-if="!forceFacts?.can_force" :title="forceFacts?.reason||'尚无经核实的真实原结转事实或不能重结。'" type="warning" :closable="false"/>
        <template v-else>
          <p>实际原期间：{{forceFacts.period}} · 期间记录 {{forceFacts.account_period_id??'旧无状态记录（服务已核）'}}。</p>
          <ul><li v-for="move in forceFacts.original_moves" :key="move.id"><router-link :to="{path:'/finance/books',query:{tab:'journal',move_id:move.id}}">原凭证 #{{move.id}}</router-link> · {{move.date}} · {{move.source_type}} · {{actualMoney(move.amount)}}</li></ul>
          <p v-if="forceFacts.original_move_ids.length===0">服务端已核实原次没有可反向的结转凭证。</p>
          <el-input v-model="forceReason" type="textarea" :maxlength="500" placeholder="填写真实重结依据；不自动生成" :disabled="monthClosing"/>
          <el-alert v-if="forceUnknown" title="此原次重结结果尚未核实；先读取当前期间和原始凭证，不能重复重结。" type="warning" :closable="false"/>
          <el-button type="danger" :disabled="!forceAllowed" :loading="monthClosing" @click="handleMonthClose(true)">明确确认原次与重结</el-button>
        </template>
      </section>
      <div class="info-box">
        <div class="info-title">月结将自动完成以下操作</div>
        <div class="info-steps">
          <div class="info-step"><span class="info-num">1</span><span>计提固定资产折旧与无形资产摊销</span></div>
          <div class="info-step"><span class="info-num">2</span><span>按引擎计算的应纳增值税计提税金（以预检与执行结果为准，页面不写死比例）</span></div>
          <div class="info-step"><span class="info-num">3</span><span>结转损益至本年利润（12 月追加年结）</span></div>
          <div class="info-step"><span class="info-num">4</span><span>月结后自动税务核对</span></div>
        </div>
        <div class="info-footnote">附加税不在月结自动计提：由税务申报录入时过账。</div>
      </div>

      <div v-if="lastResult" class="result-box">
        <div class="result-title">上次月结结果 ({{ lastPeriod }})</div>
        <div class="result-grid">
          <div class="result-item"><span class="result-label">折旧笔数</span><span class="result-value">{{ lastResult.depreciation_count ?? '-' }}</span></div>
          <div class="result-item"><span class="result-label">当前增值税</span><span class="result-value">{{ actualMoney(lastResult.curr_vat) }}</span></div>
          <div class="result-item"><span class="result-label">所得税</span><span class="result-value">{{ actualMoney(lastResult.target_income_tax) }}</span></div>
        </div>
      </div>

      <el-alert
        v-if="lastResult?.income_tax_unconfirmed"
        type="warning" :closable="false" show-icon class="income-tax-hint"
      >
        <template #title>{{ incomeTaxNote }}</template>
        <el-button type="primary" link @click="openAccountSettings">去账本设置补录从业人数 / 资产总额</el-button>
      </el-alert>
    </el-card>
  </div>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import StatCards from '../components/StatCards.vue'
import PageHeader from '../components/PageHeader.vue'
import MonthClosePreview from '../components/MonthClosePreview.vue'
import {
  runMonthClose, monthCloseResultMessage, MONTH_CLOSE_CANCELLED,needsProjectCloseConfirmation,
} from '../utils/monthClose'
import { formatMoney } from '../utils/format'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { handleError } from '../utils/errorHandler'
import { currentMonth } from '../utils/date'
import {createLedgerScope} from '../utils/ledgerScope'
import { useAccountStore } from '../stores/account'

const accountStore=useAccountStore()
const authority=createLedgerScope()
const openAccountSettings = () => accountStore.requestAccountSettings()

const period = ref(currentMonth())
const monthClosing = ref(false)
const lastResult=ref(null),verifiedPreview=ref(null),forceReason=ref(''),forceUnknown=ref(false)
const ordinaryAllowed=computed(()=>!monthClosing.value&&authority.capture().writable&&authority.capture().verified&&verifiedPreview.value?.closed_state?.closed===false&&(verifiedPreview.value?.can_close===true||needsProjectCloseConfirmation(verifiedPreview.value)))
const actualMoveId=id=>Number.isInteger(id)&&id>0
function validatedForce(data){
 const review=data?.force_review
 if(!review||typeof review.can_force!=='boolean'||review.period!==period.value)return null
 if(!review.can_force)return review
 const ids=review.original_move_ids,moves=review.original_moves
 if(!(review.account_period_id===null||actualMoveId(review.account_period_id))||!Array.isArray(ids)||!Array.isArray(moves)||ids.length!==moves.length||new Set(ids).size!==ids.length||!ids.every(actualMoveId)||!moves.every(move=>actualMoveId(move.id)&&ids.includes(move.id)&&typeof move.date==='string'&&move.date.slice(0,7)===review.period&&typeof move.source_type==='string'&&move.amount!=null&&Number.isFinite(Number(move.amount)))||new Set(moves.map(move=>move.id)).size!==ids.length)return null
 return review
}
const forceFacts=computed(()=>validatedForce(verifiedPreview.value))
const forceAllowed=computed(()=>!monthClosing.value&&!forceUnknown.value&&authority.auth.isAdmin&&authority.capture().writable&&authority.capture().verified&&verifiedPreview.value?.closed_state?.closed===true&&forceFacts.value?.can_force===true&&forceReason.value.trim())
const actualMoney=v=>v==null?'待核':'¥'+formatMoney(v)
const lastPeriod = ref('')
const previewRef = ref(null)
// 月结状态与可执行状态都取后端预检（判据唯一真相源），页面不再自建 closedMonths 数组
const closedLabel = ref('读取中')
const closedColor = ref('warning')
const canCloseLabel = ref('读取中')
const canCloseColor = ref('warning')

const incomeTaxNote = computed(() => lastResult.value?.income_tax_note
  || '小微资格待核：预计计提为参考值，不可据此过账；请补录从业人数与资产总额后重读预检')

function markCardsPending() {
  verifiedPreview.value=null
  closedLabel.value = '待核对预检'
  closedColor.value = 'warning'
  canCloseLabel.value = '待核对预检'
  canCloseColor.value = 'warning'
}
watch([period,authority.key],()=>{markCardsPending();lastResult.value=null;lastPeriod.value='';forceReason.value='';forceUnknown.value=false},{flush:'sync'})

function syncCards(data) {
  if (!data) { markCardsPending(); return }
  verifiedPreview.value=data
  closedLabel.value = data.closed_state?.label || '未知'
  closedColor.value = data.closed_state?.closed ? undefined : 'warning'
  canCloseLabel.value = data.can_close ? '可执行' : needsProjectCloseConfirmation(data)?'待确认项目成本':'存在阻断'
  canCloseColor.value = data.can_close ? undefined : needsProjectCloseConfirmation(data)?'warning':'danger'
}

async function handleMonthClose(force=false) {
  const scope=authority.capture(),selectedPeriod=period.value,preview=verifiedPreview.value
  const same=()=>authority.same(scope)&&period.value===selectedPeriod
  const review=force?forceFacts.value:null,reason=force?forceReason.value.trim():null
  const allowed=()=>force?forceAllowed.value:ordinaryAllowed.value
  if(!scope.verified||!scope.writable||monthClosing.value||!allowed())return
  if (!selectedPeriod) { ElMessage.warning('请先选择月结期间'); return }
  try {
    await ElMessageBox.confirm(
      force?[`实际重结期间：${selectedPeriod}`,`原期间记录：${review.account_period_id??'旧无记录'}`,...review.original_moves.map(move=>`原凭证 #${move.id} ${move.date} ${move.source_type} ${actualMoney(move.amount)}`),`本人真实重结依据：${reason}`,'按同一原次冲回并重做，关期或申报保护由服务实际核验。'].join('\n'):[
        `准备结账：${selectedPeriod}。`,
        '点「执行月结」会生成折旧、摊销、税金计提和损益结转凭证。',
        '月结后，该期间凭证会锁定。要更正，请走冲红重结。',
        '未结转项目成本会单独提示；资格待核等硬阻断不会被跳过。',
        '尚未核对完，请取消并查看预检。',
      ].join('\n'),
      force?'强制重结原期间确认':'月结确认',
      { confirmButtonText: force?'确认指定原次重结':'执行月结', cancelButtonText: '取消', type: 'warning' })
  } catch { return }
  if(!same()||monthClosing.value||verifiedPreview.value!==preview||!allowed()||(force&&(forceFacts.value!==review||forceReason.value.trim()!==reason)))return
  monthClosing.value=true
  try {
    const res=await runMonthClose(selectedPeriod,{scope:scope.api,isCurrent:()=>same()&&verifiedPreview.value===preview&&(!force||forceReason.value.trim()===reason),...(force?{force:true,reason,expectedPeriodId:review.account_period_id,expectedCloseMoveIds:[...review.original_move_ids]}:{})})
    if(!same())return
    if (res === MONTH_CLOSE_CANCELLED) return
    // 前端带 X-Operator: user，不走 AI 网关信封，响应就是扁平结果 dict
    const data = res ?? {}
    const actual=await previewRef.value?.refresh?.()
    if(!same())return
    const notice=monthCloseResultMessage(selectedPeriod,actual||{})
    if(force){
      const after=validatedForce(actual),changed=after?.original_move_ids&&[...review.original_move_ids].sort((a,b)=>a-b).join(',')!==[...after.original_move_ids].sort((a,b)=>a-b).join(',')
      if(data?.closed_state?.closed===true&&actual?.closed_state?.closed===true&&after?.account_period_id===data.account_period_id&&changed){ElMessage.success('已读回新结转与当前已关期间');forceUnknown.value=false;forceReason.value=''}
      else{forceUnknown.value=true;ElMessage.warning('已关状态本身不足以证明重结成功；请重新核实原结转与当前凭证。')}
    }else if(notice.type==='success')ElMessage.success(notice.text)
    else ElMessage.warning(notice.text)
    lastResult.value = data
    lastPeriod.value=selectedPeriod
    let msg = ''
    if (data.curr_vat !== undefined) msg += `\n当前增值税: ¥${data.curr_vat}`
    if (data.target_income_tax !== undefined) msg += `\n所得税: ¥${data.target_income_tax}`
    if (data.depreciation_count !== undefined) msg += `\n折旧: ${data.depreciation_count}项`
    if (msg) ElMessage({ type: 'info', message: `月结详情:${msg}`, duration: 6000 })
    // 上面的只读预检才是当前是否关账的实际依据。
  } catch (e) {if(same()){if(force)forceUnknown.value=true;await previewRef.value?.refresh?.();if(same())handleError(e,{defaultMsg:'月结原次结果待核，请先重新读取实际期间状态'})}}
  finally { monthClosing.value = false }
}

useAccountAwareData(() => { previewRef.value?.refresh?.() })
</script>

<style scoped>
.preview-box { margin-bottom:16px; }
.info-box { background:var(--bg-elevated); border:1px solid var(--border-lighter); border-radius:12px; padding:20px; margin-bottom:16px; }
.info-title { font-size:14px; font-weight:600; color:var(--text-primary); margin-bottom:12px; }
.info-steps { display:flex; flex-direction:column; gap:8px; }
.info-step { display:flex; align-items:center; gap:10px; font-size:13px; color:var(--text-regular); }
.info-num { width:22px; height:22px; border-radius:50%; background:var(--primary-light); color:var(--primary); font-size:12px; font-weight:700; display:flex; align-items:center; justify-content:center; flex-shrink:0; }
.info-footnote { margin-top:12px; font-size:12px; color:var(--text-secondary); }

.result-box { background:var(--bg-elevated); border:1px solid var(--border-lighter); border-radius:12px; padding:20px; }
.result-title { font-size:14px; font-weight:600; color:var(--text-primary); margin-bottom:12px; }
.result-grid { display:grid; grid-template-columns:repeat(4,1fr); gap:12px; }
.result-item { background:var(--bg-card); border-radius:8px; padding:12px; text-align:center; }
.result-label { display:block; font-size:11px; color:var(--text-secondary); margin-bottom:4px; }
.result-value { font-size:18px; font-weight:700; color:var(--text-primary); font-family:var(--font-mono); }
.income-tax-hint { margin-top:12px; }
</style>
