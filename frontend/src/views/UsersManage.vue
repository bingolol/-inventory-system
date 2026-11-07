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
        title="新用户创建后即可用所设密码登录，与您共用当前账本；用户自己可登录后通过右上角菜单修改密码。"
        type="info"
        :closable="false"
        style="margin-bottom: 16px;"
      />

      <el-table :data="users" stripe v-loading="listLoading" empty-text="暂无用户">
        <el-table-column label="用户名" prop="username" min-width="160" />
        <el-table-column label="角色" min-width="100">
          <template #default="{ row }">
            <el-tag :type="row.role === 'admin' ? 'danger' : 'info'" size="small">
              {{ row.role === 'admin' ? '管理员' : '普通用户' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="状态" min-width="90">
          <template #default="{ row }">
            <el-tag :type="row.is_active ? 'success' : 'warning'" size="small">
              {{ row.is_active ? '启用' : '停用' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="创建时间" prop="created_at" min-width="150" />
      </el-table>
    </el-card>

    <!-- 建号对话框 -->
    <el-dialog v-model="createDialogVisible" title="新建用户" width="400px" :close-on-click-modal="false">
      <el-form ref="userFormRef" :model="userForm" :rules="userRules" label-width="90px">
        <el-form-item label="用户名" prop="username">
          <el-input v-model="userForm.username" placeholder="2-50 个字符，全局唯一" maxlength="50" show-word-limit />
        </el-form-item>
        <el-form-item label="初始密码" prop="password">
          <el-input v-model="userForm.password" type="password" show-password placeholder="至少 6 位" />
        </el-form-item>
        <el-form-item label="确认密码" prop="confirm">
          <el-input v-model="userForm.confirm" type="password" show-password />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="createDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="createLoading" @click="handleCreateUser">创建</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { ref, reactive, onMounted } from 'vue'
import api from '../api/index'
import { useAuthStore } from '../stores/auth'
import { handleError } from '../api/index'
import { ElMessage } from 'element-plus'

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
    { min: 6, message: '密码至少 6 位', trigger: 'blur' },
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

onMounted(() => {
  if (authStore.isAdmin) loadUsers()
})
</script>

<style scoped>
.card-header { display: flex; align-items: center; justify-content: space-between; }
.page-title { font-size: 15px; font-weight: 700; }
</style>
