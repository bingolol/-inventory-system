<template>
  <div class="admin-page" data-testid="admin-page">
    <div class="page-title-row"><span class="page-title">管理维护</span></div>
    <el-alert type="info" :closable="false" show-icon class="admin-note"
      title="这里只放低频维护项。日常操作回工作台；报表与凭证在「报表与办税」。" />

    <el-tabs v-model="activeTab" @tab-change="syncQuery">
      <el-tab-pane label="账本设置" name="account"><FlowGuidance title="这里核对当前账本的名称与业务设置">先确认左上角当前账本；需要修改再打开设置，不在此重记业务。</FlowGuidance><AccountSettingsPanel /></el-tab-pane>
      <el-tab-pane label="规则库" name="rules" lazy><KnowledgeRules /></el-tab-pane>
      <el-tab-pane label="操作日志" name="logs" lazy>
        <p class="tab-hint">只显示当前账本的操作记录；换账本后列表随之切换。</p>
        <Logs />
      </el-tab-pane>
      <el-tab-pane v-if="isAdmin" label="数据备份" name="backup" lazy><FlowGuidance title="先核对备份时间，再决定是否需要新建或下载">这是数据文件备份，不是财务报表导出或恢复账本。</FlowGuidance><Backup /></el-tab-pane>
      <el-tab-pane v-if="isAdmin" label="账本成员" name="members" lazy><AccountMembersPanel /></el-tab-pane>
      <el-tab-pane v-if="isAdmin" label="用户管理" name="users" lazy><FlowGuidance title="账户维护与日常业务权限分开">先找现有用户；确需创建或重置时，请按各自的确认提示核对角色与影响。</FlowGuidance><UsersManage /></el-tab-pane>
      <el-tab-pane label="AI 助手连接" name="assistant" lazy><McpAccessPanel /></el-tab-pane>
      <el-tab-pane label="连接诊断" name="diagnosis" lazy><FlowGuidance title="核对连接到的实例">读取失败或实例有误时，先处理连接，不把空结果误当成空账本。</FlowGuidance><ConnectionStatus detailed /></el-tab-pane>
    </el-tabs>
  </div>
</template>

<script setup>
import FlowGuidance from '../components/FlowGuidance.vue'
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useAuthStore } from '../stores/auth'
import AccountSettingsPanel from '../components/AccountSettingsPanel.vue'
import KnowledgeRules from './KnowledgeRules.vue'
import Logs from './Logs.vue'
import Backup from './Backup.vue'
import UsersManage from './UsersManage.vue'
import AccountMembersPanel from '../components/AccountMembersPanel.vue'
import ConnectionStatus from '../components/ConnectionStatus.vue'
import McpAccessPanel from '../components/McpAccessPanel.vue'

const route = useRoute(); const router = useRouter(); const auth = useAuthStore()
const isAdmin = computed(() => auth.role === 'admin')
const TABS = ['account', 'rules', 'logs', 'backup', 'users','members', 'diagnosis', 'assistant']
const activeTab = ref(TABS.includes(route.query.tab) ? route.query.tab : 'account')
// 非管理员直达 ?tab=backup 时退回账本设置，不能靠 v-if 留一个空白 tab
watch(() => route.query.tab, tab => {
  const next = TABS.includes(tab) ? tab : 'account'
  activeTab.value = (!isAdmin.value && ['backup', 'users','members'].includes(next)) ? 'account' : next
}, { immediate: true })
function syncQuery(tab) { router.replace({ query: { ...route.query, tab } }) }
</script>

<style scoped>
.admin-page { display: flex; flex-direction: column; gap: 12px; }
.admin-note { margin-bottom: 4px; }
.page-title-row { margin-bottom: 0; }
</style>
