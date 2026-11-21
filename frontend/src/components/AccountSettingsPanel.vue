<template>
  <div class="acct-panel">
    <p>当前账本：<b>{{ account?.name || '尚未选择' }}</b></p>
    <el-descriptions :column="2" border size="small">
      <el-descriptions-item label="纳税人身份">{{ taxpayerIdentityLabel(account?.taxpayer_type) }}</el-descriptions-item>
      <el-descriptions-item label="账本编号">{{ account?.id }}</el-descriptions-item>
      <el-descriptions-item label="从业人数">{{ account?.employee_count ?? '未采集' }}</el-descriptions-item>
      <el-descriptions-item label="资产总额">{{ account?.total_assets ?? '未采集' }}</el-descriptions-item>
    </el-descriptions>
    <p class="hint">修改名称与参考值请在左侧栏「✎」；期间资格（小型微利）请用侧栏「微」；
      期初余额在「报表与办税 → 资产负债表/利润表 → 期初余额」。</p>
    <div class="acts">
      <el-button @click="accountStore.requestAccountSettings()">打开账本设置</el-button>
      <el-button @click="$router.push('/financial-reports?tab=opening-balance')">去维护期初余额</el-button>
    </div>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { useAccountStore } from '../stores/account'
import { taxpayerIdentityLabel } from '../utils/taxpayerIdentity'
const accountStore = useAccountStore()
const account = computed(() => accountStore.currentAccount)
</script>

<style scoped>
.acct-panel { display: flex; flex-direction: column; gap: 12px; }
.hint { font-size: 12px; color: var(--text-placeholder); line-height: 1.7; }
.acts { display: flex; gap: 8px; }
</style>
