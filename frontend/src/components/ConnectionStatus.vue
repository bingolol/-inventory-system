<template>
  <section class="connection-status" aria-label="连接信息">
    <p v-if="error || accountStore.connectionError" role="alert">{{ error || accountStore.connectionError }}</p>
    <template v-else-if="identity">
      <p :title="identity.instance_id">实例 {{ identity.instance_id.slice(0, 12) }}</p>
      <p :title="identity.workspace_id">工作区 {{ identity.workspace_id.slice(0, 12) }}</p>
      <p>{{ accountStore.currentAccount?.name || '尚未选择账本' }}<template v-if="accountStore.currentAccountId"> · 编号 {{ accountStore.currentAccountId }}</template></p>
    </template>
    <p v-else role="status">正在核对连接…</p>
    <el-button v-if="error || accountStore.connectionError" size="small" :loading="loading" @click="loadIdentity">重新核对</el-button>
    <el-button size="small" text @click="switchConnection">切换连接</el-button>
    <p v-if="switching" class="switch-help">重新连接会退出当前登录并清除账本选择。核对启动的项目后再继续。</p>
    <el-button v-if="switching" size="small" @click="confirmSwitch">重新连接并登录</el-button>
  </section>
</template>

<script setup>
import { onMounted, ref } from 'vue'
import api from '../api/index'
import { forgetConnection } from '../api/instanceConnection'
import { useAccountStore } from '../stores/account'
import { useAuthStore } from '../stores/auth'

const accountStore = useAccountStore()
const authStore = useAuthStore()
const identity = ref(null)
const loading = ref(false)
const error = ref('')
const switching = ref(false)

async function loadIdentity() {
  loading.value = true
  error.value = ''
  try { identity.value = (await api.get('/health')).identity }
  catch (cause) { error.value = cause.message || '连接核对失败，请检查启动的项目。' }
  finally { loading.value = false }
}

function switchConnection() { switching.value = !switching.value }
function confirmSwitch() {
  forgetConnection()
  authStore.clearSession()
  accountStore.setCurrentAccount('')
  accountStore.bindInstance('')
  window.location.assign('/login')
}
onMounted(loadIdentity)
</script>

<style scoped>
.connection-status { padding: 12px 16px; border-top: 1px solid var(--sidebar-border); font-size: 12px; color: var(--text-regular); overflow-wrap: anywhere; }
.connection-status p { margin-bottom: 4px; }
.connection-status .el-button { margin: 4px 4px 0 0; }
.switch-help { margin-top: 8px; }
</style>
