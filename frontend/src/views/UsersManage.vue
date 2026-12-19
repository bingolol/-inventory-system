<template>
  <div class="users-page">
    <el-card shadow="never">
      <template #header>
        <div class="card-header">
          <span class="page-title">用户管理</span>
          <el-button type="primary" @click="openCreateDialog">
            <el-icon><Plus /></el-icon>
            新建用户
          </el-button>
        </div>
      </template>

      <el-alert
        title="账号只能由管理员创建。新用户首次登录必须修改初始密码；重置密码后同样强制改密，并立即吊销该用户的全部登录会话。"
        type="info"
        :closable="false"
        style="margin-bottom: 16px;"
      />

      <el-table :data="users" stripe v-loading="listLoading" empty-text="暂无用户">
        <el-table-column label="用户名" prop="username" min-width="150" />
        <el-table-column label="角色" min-width="100">
          <template #default="{ row }">
            <el-tag :type="row.role === 'admin' ? 'danger' : 'info'" size="small">
              {{ row.role === 'admin' ? '管理员' : '普通用户' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="状态" min-width="110">
          <template #default="{ row }">
            <el-tag :type="row.is_active ? 'success' : 'warning'" size="small">
              {{ row.is_active ? '启用' : '停用' }}
            </el-tag>
            <el-tag v-if="row.locked_until" type="danger" size="small" style="margin-left: 6px;">
              已锁定
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="密码状态" min-width="100">
          <template #default="{ row }">
            <el-tag v-if="row.must_change_password" type="warning" size="small">需改密</el-tag>
            <span v-else class="muted">正常</span>
          </template>
        </el-table-column>
        <el-table-column label="最近登录" min-width="150">
          <template #default="{ row }">
            <span class="muted">{{ row.last_login_at || '从未登录' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="创建时间" prop="created_at" min-width="150" />
        <el-table-column label="操作" min-width="220" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click="handleResetPassword(row)">重置密码</el-button>
            <el-button v-if="row.locked_until" link type="warning" @click="handleUnlock(row)">解锁</el-button>
            <el-button
              link
              :type="row.is_active ? 'danger' : 'success'"
              :disabled="row.username === authStore.username"
              @click="handleToggleStatus(row)"
            >
              {{ row.is_active ? '停用' : '启用' }}
            </el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <!-- 建号对话框 -->
    <el-dialog v-model="createDialogVisible" title="新建用户" width="400px" :close-on-click-modal="false">
      <FlowGuidance title="先核对用户名与角色" check>
        角色决定可看到的功能；创建后按现有窗口处理仅显示一次的临时密码。
      </FlowGuidance>
      <el-form ref="userFormRef" :model="userForm" :rules="userRules" label-width="90px">
        <el-form-item label="用户名" prop="username">
          <el-input v-model="userForm.username" placeholder="2-50 个字符，全局唯一" maxlength="50" show-word-limit />
        </el-form-item>
        <el-form-item label="初始密码" prop="password">
          <el-input v-model="userForm.password" type="password" show-password placeholder="至少 8 位，含字母和数字" />
        </el-form-item>
        <el-form-item label="确认密码" prop="confirm">
          <el-input v-model="userForm.confirm" type="password" show-password />
        </el-form-item>
        <el-alert
          title="用户首次登录后必须先修改初始密码。"
          type="warning"
          :closable="false"
          show-icon
        />
      </el-form>
      <template #footer>
        <el-button @click="createDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="createLoading" @click="handleCreateUser">创建</el-button>
      </template>
    </el-dialog>

    <!-- 重置密码结果：只显示一次 -->
    <el-dialog v-model="tempPwdVisible" title="临时密码（只显示一次）" width="420px" :close-on-click-modal="false">
      <FlowGuidance title="先核对账号，再复制密码" check>
        关闭后不能再次查看。请用安全方式私下交给对应用户；用户首次登录仍需改密。
      </FlowGuidance>
      <div class="temp-pwd">
        <div class="temp-pwd-name">{{ tempPwd.username }}</div>
        <code class="temp-pwd-code">{{ tempPwd.password }}</code>
      </div>
      <template #footer>
        <el-button @click="copyTempPassword">复制密码</el-button>
        <el-button type="primary" @click="tempPwdVisible = false">我已记录</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import FlowGuidance from '../components/FlowGuidance.vue'
import { ref, reactive, onMounted } from 'vue'
import api from '../api/index'
import { useAuthStore } from '../stores/auth'
import { handleError } from '../api/index'
import { ElMessage, ElMessageBox } from 'element-plus'

const authStore = useAuthStore()
const users = ref([])
const listLoading = ref(false)

const loadUsers = async () => {
  listLoading.value = true
  try {
    const data = await api.get('/auth/users')
    users.value = data.users ?? []
  } catch (e) {
    handleError(e, { defaultMsg: '获取用户列表失败' })
  } finally {
    listLoading.value = false
  }
}

// ── 建号 ──
const createDialogVisible = ref(false)
const createLoading = ref(false)
const userFormRef = ref(null)
const userForm = reactive({ username: '', password: '', confirm: '' })
const userRules = {
  username: [
    { required: true, message: '请输入用户名', trigger: 'blur' },
    { min: 2, max: 50, message: '用户名 2-50 个字符', trigger: 'blur' },
  ],
  password: [
    { required: true, message: '请输入初始密码', trigger: 'blur' },
    { min: 8, message: '密码至少 8 位', trigger: 'blur' },
    {
      validator: (rule, value, cb) => (/[A-Za-z]/.test(value || '') && /\d/.test(value || ''))
        ? cb()
        : cb(new Error('密码必须同时包含字母和数字')),
      trigger: 'blur',
    },
  ],
  confirm: [
    { required: true, message: '请确认密码', trigger: 'blur' },
    { validator: (rule, value, cb) => value === userForm.password ? cb() : cb(new Error('两次密码不一致')), trigger: 'blur' },
  ],
}

function openCreateDialog() {
  userForm.username = ''
  userForm.password = ''
  userForm.confirm = ''
  userFormRef.value?.clearValidate()
  createDialogVisible.value = true
}

async function handleCreateUser() {
  const valid = await userFormRef.value?.validate().catch(() => false)
  if (!valid) return
  createLoading.value = true
  try {
    await api.post('/auth/users', { username: userForm.username, password: userForm.password })
    ElMessage.success(`用户「${userForm.username}」创建成功，请把用户名和初始密码告知对方`)
    createDialogVisible.value = false
    await loadUsers()
  } catch (e) {
    handleError(e, { defaultMsg: '创建用户失败' })
  } finally {
    createLoading.value = false
  }
}

// ── 重置密码 ──
const tempPwdVisible = ref(false)
const tempPwd = reactive({ username: '', password: '' })

async function handleResetPassword(row) {
  try {
    await ElMessageBox.confirm(
      [
        `账号：${row.username}`,
        '重置会让该用户现在的登录失效。',
        '临时密码只显示一次，下次登录必须改密。',
      ].join('\n'),
      '重置密码',
      { type: 'warning', confirmButtonText: '重置', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  try {
    const data = await api.post(`/auth/users/${row.id}/reset-password`, {})
    tempPwd.username = data.username
    tempPwd.password = data.temporary_password
    tempPwdVisible.value = true
    await loadUsers()
  } catch (e) {
    handleError(e, { defaultMsg: '重置密码失败' })
  }
}

async function copyTempPassword() {
  try {
    await navigator.clipboard.writeText(tempPwd.password)
    ElMessage.success('已复制到剪贴板')
  } catch {
    ElMessage.warning('复制失败，请手动选择密码复制')
  }
}

// ── 解锁 / 启停 ──
async function handleUnlock(row) {
  try {
    await api.post(`/auth/users/${row.id}/unlock`, {})
    ElMessage.success(`已解锁「${row.username}」`)
    await loadUsers()
  } catch (e) {
    handleError(e, { defaultMsg: '解锁失败' })
  }
}

async function handleToggleStatus(row) {
  const nextActive = !row.is_active
  try {
    await ElMessageBox.confirm(
      [
        `账号：${row.username}`,
        nextActive ? '启用后，该账号可以重新登录。' : '停用后，当前登录会失效，也不能再次登录。',
      ].join('\n'),
      nextActive ? '启用账号' : '停用账号',
      { type: 'warning', confirmButtonText: nextActive ? '启用' : '停用', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  try {
    await api.post(`/auth/users/${row.id}/status`, { is_active: nextActive })
    ElMessage.success(nextActive ? '账号已启用' : '账号已停用')
    await loadUsers()
  } catch (e) {
    handleError(e, { defaultMsg: '修改账号状态失败' })
  }
}

onMounted(() => {
  if (authStore.isAdmin) loadUsers()
})
</script>

<style scoped>
.card-header { display: flex; align-items: center; justify-content: space-between; }
.page-title { font-size: 15px; font-weight: 700; }
.muted { color: #909399; font-size: 13px; }
.temp-pwd { display: flex; flex-direction: column; gap: 8px; }
.temp-pwd-name { font-size: 13px; color: #606266; }
.temp-pwd-code {
  display: block;
  padding: 12px;
  background: #f5f7fa;
  border: 1px dashed #c0c4cc;
  border-radius: 6px;
  font-size: 20px;
  letter-spacing: 2px;
  text-align: center;
  user-select: all;
}
</style>
