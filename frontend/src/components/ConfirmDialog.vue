<template>
  <el-dialog
    v-model="visible"
    class="pending-approval-dialog"
    :title="dialogTitle"
    width="min(640px, calc(100vw - 28px))"
    align-center
    :close-on-click-modal="false"
    :close-on-press-escape="!canApprove"
    :show-close="!canApprove"
    destroy-on-close
  >
    <div class="confirm-body">
      <section class="approval-card" v-for="{ item, copy } in approvalCards" :key="item.confirm_token">
        <header>
          <span class="approval-kicker">{{ item.kind === 'command' ? '助手发起' : '提交后立即执行' }}</span>
          <h3 v-if="copy">{{ copy.title }}</h3>
        </header>
        <div class="detail-summary">
          <template v-if="copy">
            <dl class="approval-facts">
              <div v-for="fact in copy.facts" :key="fact.label" class="approval-fact">
                <dt>{{ fact.label }}</dt>
                <dd :class="{ 'approval-amount': fact.amount }">{{ fact.value }} <small v-if="fact.id">#{{ fact.id }}</small></dd>
              </div>
            </dl>
            <p v-for="detail in copy.details" :key="detail" class="approval-extra">{{ detail }}</p>
          </template>
          <p v-else class="approval-raw">{{ item.summary }}</p>
        </div>
        <div class="approval-effect">
          <template v-if="item.kind === 'command'">
            <p><strong>允许助手继续：</strong>这一步不入账。</p>
            <p>允许后，回到助手对话，让它完成这笔操作。</p>
            <p><strong>不允许：</strong>取消本次请求。</p>
          </template>
          <template v-else>
            <p><strong>确认执行：</strong>现在就执行上面的操作。</p>
            <p><strong>不允许：</strong>取消本次请求。</p>
          </template>
        </div>
        <el-alert v-if="!canApprove" title="账本只读或确认所属代际已变化，旧批准不可继续使用" type="warning" :closable="false" />
        <div v-else class="detail-actions">
          <el-button @click="handleCancel(item)">不允许</el-button>
          <el-button :type="item.kind === 'command' ? 'primary' : 'danger'" @click="handleConfirm(item)" :loading="item._loading">
            {{ item.kind === 'command' ? '允许助手继续' : '确认执行' }}
          </el-button>
        </div>
      </section>
    </div>
    <template v-if="pendingItems.length > 1 && canApprove" #footer>
      <el-button @click="handleCancelAll">全部取消</el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import { computed, ref, onMounted, onUnmounted } from 'vue'
import { confirmationCardCopy } from '../utils/confirmationCardCopy'
import { ElMessage } from 'element-plus'
import api from '../api/index'
import { useAccountStore } from '../stores/account'
import {useAuthStore} from '../stores/auth'
import { handleError } from '../utils/errorHandler'

const accountStore = useAccountStore()
const ledgerUid=accountStore.currentLedgerUid
const revision=accountStore.currentLedgerRevision
const grant=accountStore.currentLedgerGrant
const selection=accountStore.selectionRevision
const auth=useAuthStore()
const session=auth.sessionRevision
const instance=accountStore.instanceId
const scope={_boundLedgerUid:ledgerUid,_boundLedgerRevision:revision,_boundLedgerGrant:grant,_boundInstanceId:instance,_boundAuthSession:session}
let alive=true
const sameScope=()=>alive&&ledgerUid===accountStore.currentLedgerUid&&revision===accountStore.currentLedgerRevision&&grant===accountStore.currentLedgerGrant&&selection===accountStore.selectionRevision&&
  session===auth.sessionRevision&&instance===accountStore.instanceId
const canApprove=computed(()=>sameScope()&&accountStore.currentLedgerWritable)
const visible = ref(false)
const pendingItems = ref([])
const approvalCards = computed(() => pendingItems.value.map(item => ({ item, copy: confirmationCardCopy(item) })))
const dialogTitle = computed(() => {
  if (pendingItems.value.length > 1) return '逐条核对待确认操作'
  return pendingItems.value[0]?.kind === 'command' ? '是否允许助手继续？' : '是否确认执行？'
})

let pollTimer = null

// 轮询获取待确认列表
const pollPending = async () => {
  if(!ledgerUid||!sameScope())return
  try {
    const res = await api.get('/confirm/pending', scope)
    if(!sameScope())return
    const items = res.pending || []
    // 合并：保留已有的 _loading 状态
    const loadingMap = {}
    for (const item of pendingItems.value) {
      if (item._loading) loadingMap[item.confirm_token] = true
    }
    // 已批准的项不再展示：AI 带令牌重试后命令才会落地，留在框里会一直挂在屏幕上
    pendingItems.value = items
      .filter(item => !item.approved)
      .map(item => ({
        ...item,
        _loading: loadingMap[item.confirm_token] || false
      }))
    visible.value = pendingItems.value.length > 0
  } catch (e) {
    console.error('轮询待确认请求失败:', e)
  }
}

// 确认执行
const handleConfirm = async (item) => {
  if(!canApprove.value)return
  item._loading = true
  try {
    await api.post(`/confirm/${item.confirm_token}`, undefined, scope)
    if(!sameScope())return
    if (item.kind === 'command') {
      // 命令形状：这一步只代表「用户允许」，真正的执行由 AI 带令牌重试触发
      ElMessage.success('已允许，尚未入账。请回到助手对话继续。')
    } else {
      ElMessage.success(`${item.summary} 执行成功`)
    }
    // 从列表中移除
    pendingItems.value = pendingItems.value.filter(i => i.confirm_token !== item.confirm_token)
    visible.value = pendingItems.value.length > 0
  } catch (e) {
    handleError(e, { defaultMsg: '执行失败，请检查该操作是否符合业务规则' })
  } finally {
    item._loading = false
  }
}

// 取消单个
const handleCancel = async (item) => {
  if(!canApprove.value)return
  try {
    await api.delete(`/confirm/${item.confirm_token}`, scope)
    if(!sameScope())return
    ElMessage.info('已取消本次请求')
    pendingItems.value = pendingItems.value.filter(i => i.confirm_token !== item.confirm_token)
    visible.value = pendingItems.value.length > 0
  } catch (e) {
    handleError(e, { defaultMsg: '取消失败，请检查网络连接' })
  }
}

// 全部取消
const handleCancelAll = async () => {
  if(!canApprove.value)return
  const tokens = pendingItems.value.map(i => i.confirm_token)
  for (const token of tokens) {
    if(!canApprove.value)return
    try {
      await api.delete(`/confirm/${token}`, scope)
    } catch (e) { /* ignore */ }
  }
  if(!sameScope())return
  await pollPending()
}

// 暴露给外部：收到 202 时手动触发轮询
const triggerPoll = () => {
  pollPending()
}

defineExpose({ triggerPoll })

onMounted(() => {
  // 每 3 秒轮询一次
  pollPending()
  pollTimer = setInterval(pollPending, 3000)
  // 暴露轮询方法给全局，让 axios 拦截器收到 202 时可以触发
  window.__confirmDialogPoll = pollPending
})

onUnmounted(() => {
  alive=false
  if (pollTimer) clearInterval(pollTimer)
  window.__confirmDialogPoll = null
})
</script>

<style scoped>
.pending-approval-dialog {
  max-inline-size: calc(100vw - 28px);
  max-block-size: calc(100dvh - 24px);
  display: flex;
  flex-direction: column;
}
.pending-approval-dialog :deep(.el-dialog__body) {
  min-block-size: 0;
  overflow-y: auto;
}
.confirm-body {
  display: grid;
  gap: var(--spacing-4);
}
.approval-card {
  display: grid;
  gap: var(--spacing-3);
  padding: var(--spacing-3) var(--spacing-4);
  border: 1px solid var(--border-light);
  border-radius: var(--radius-md);
  background: var(--bg-card);
  color: var(--text-primary);
  min-inline-size: 0;
}
.approval-kicker { color: var(--text-secondary); font-size: 13px; }
.approval-card h3 { font-size: 17px; line-height: 1.45; margin: 4px 0 0; }
.detail-summary { min-inline-size: 0; overflow-wrap: anywhere; }
.approval-facts { margin: 0; }
.approval-fact {
  display: grid;
  grid-template-columns: 132px minmax(0, 1fr);
  align-items: baseline;
  gap: var(--spacing-2);
  padding-block: 5px;
  border-block-start: 1px solid var(--border-lighter);
  font-size: 15px;
  line-height: 1.5;
}
.approval-fact dt, .approval-fact small { color: var(--text-secondary); }
.approval-fact dd { margin: 0; font-weight: 600; }
.approval-fact .approval-amount { color: var(--primary-dark); font-size: 24px; line-height: 1.2; font-variant-numeric: tabular-nums; }
.approval-extra, .approval-raw { margin: 0; line-height: 1.65; font-size: 14px; white-space: pre-line; }
.approval-extra + .approval-extra { margin-block-start: var(--spacing-1); }
.approval-effect {
  padding: var(--spacing-2) var(--spacing-3);
  background: var(--primary-light);
  color: var(--text-primary);
  border-inline-start: 3px solid var(--primary);
  border-radius: var(--radius-sm);
}
.approval-effect p { margin: 0; font-size: 14px; line-height: 1.6; }
.approval-effect p + p { margin-block-start: 4px; }
.detail-actions {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: var(--spacing-2);
}
.detail-actions .el-button { margin: 0; min-block-size: 36px; }
@media (max-width: 520px) {
  .approval-card { padding-inline: var(--spacing-3); }
  .approval-fact { grid-template-columns: 108px minmax(0, 1fr); gap: 6px; font-size: 14px; }
  .approval-fact .approval-amount { font-size: 22px; }
}
</style>
