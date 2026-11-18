<template>
  <div class="admin-page" data-testid="admin-page">
    <div class="page-title-row"><span class="page-title">管理维护</span></div>
    <el-alert type="info" :closable="false" show-icon class="admin-note"
      title="这里只放低频维护项。日常操作回工作台；报表与凭证在「报表与办税」。" />

    <el-tabs v-model="activeTab" @tab-change="syncQuery">
      <el-tab-pane label="账本设置" name="account"><AccountSettingsPanel /></el-tab-pane>
      <el-tab-pane label="规则库" name="rules" lazy><KnowledgeRules /></el-tab-pane>
      <el-tab-pane label="操作日志" name="logs" lazy>
        <p class="tab-hint">只显示当前账本的操作记录；换账本后列表随之切换。</p>
        <Logs />
      </el-tab-pane>
      <el-tab-pane v-if="isAdmin" label="数据备份" name="backup" lazy><Backup /></el-tab-pane>
      <el-tab-pane v-if="isAdmin" label="用户管理" name="users" lazy><UsersManage /></el-tab-pane>
      <el-tab-pane label="连接诊断" name="diagnosis" lazy><ConnectionStatus detailed /></el-tab-pane>
    </el-tabs>
  </div>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useAuthStore } from '../stores/auth'
import AccountSettingsPanel from '../components/AccountSettingsPanel.vue'
import KnowledgeRules from './KnowledgeRules.vue'
import Logs from './Logs.vue'
import Backup from './Backup.vue'
import UsersManage from './UsersManage.vue'
import ConnectionStatus from '../components/ConnectionStatus.vue'

const route = useRoute(); const router = useRouter(); const auth = useAuthStore()
const isAdmin = computed(() => auth.role === 'admin')
const TABS = ['account', 'rules', 'logs', 'backup', 'users', 'diagnosis']
const activeTab = ref(TABS.includes(route.query.tab) ? route.query.tab : 'account')
// 非管理员直达 ?tab=backup 时退回账本设置，不能靠 v-if 留一个空白 tab
watch(() => route.query.tab, tab => {
  const next = TABS.includes(tab) ? tab : 'account'
  activeTab.value = (!isAdmin.value && ['backup', 'users'].includes(next)) ? 'account' : next
}, { immediate: true })
function syncQuery(tab) { router.replace({ query: { ...route.query, tab } }) }
</script>

<style scoped>
.admin-page { display: flex; flex-direction: column; gap: 12px; }
.admin-note { margin-bottom: 4px; }
.page-title-row { margin-bottom: 0; }
</style>
