<template>
  <div class="login-page">
    <div class="login-container">
      <div class="login-brand">
        <div class="brand-icon">
          <img class="login-magpie" src="/inventory-magpie.png" alt="" width="48" height="48" />
        </div>
        <h1 class="brand-title">进销存管理系统</h1>
        <p class="brand-desc">库存 · 采购 · 销售 · 财务 一体化管理</p>
      </div>

      <el-card class="login-card" shadow="never">
        <template v-if="!isReady">
          <div class="loading-state">
            <el-icon class="is-loading" :size="24"><Loading /></el-icon>
            <span>正在检查系统状态...</span>
          </div>
        </template>

        <template v-else-if="isFirstTime">
          <div class="setup-header">
            <el-icon :size="28" color="#409EFF"><CircleCheckFilled /></el-icon>
            <div>
              <h3 class="setup-title">欢迎使用</h3>
              <p class="setup-desc">仅新系统需要创建管理员。首次初始化，不是登录已有账本。</p>
            </div>
          </div>

          <el-form ref="formRef" :model="form" :rules="rules" @submit.prevent="handleRegister">
            <el-form-item prop="username">
              <el-input
                v-model="form.username"
                placeholder="用户名"
                size="large"
                :prefix-icon="UserIcon"
              />
            </el-form-item>

            <el-form-item prop="password">
              <el-input
                v-model="form.password"
                type="password"
                placeholder="密码（至少8位，含字母和数字）"
                size="large"
                :prefix-icon="LockIcon"
                show-password
              />
            </el-form-item>

            <el-form-item prop="confirmPassword">
              <el-input
                v-model="form.confirmPassword"
                type="password"
                placeholder="确认密码"
                size="large"
                :prefix-icon="LockIcon"
                show-password
                @keyup.enter="handleRegister"
              />
            </el-form-item>

            <el-form-item prop="taxpayer_type">
              <el-select
                v-model="form.taxpayer_type"
                placeholder="纳税人身份（必选）"
                size="large"
                style="width: 100%"
              >
                <el-option
                  v-for="value in enumsStore.getValues('account_setup_taxpayer_type')"
                  :key="value"
                  :label="enumsStore.getLabel('taxpayer_type', value)"
                  :value="value"
                />
              </el-select>
            </el-form-item>

            <el-form-item prop="urban_tax_rate_tier">
              <el-select
                v-model="form.urban_tax_rate_tier"
                placeholder="城建税档次（必选）"
                size="large"
                style="width: 100%"
              >
                <el-option
                  v-for="value in enumsStore.getValues('urban_tax_rate_tier')"
                  :key="value"
                  :label="enumsStore.getLabel('urban_tax_rate_tier', value)"
                  :value="value"
                />
              </el-select>
            </el-form-item>

            <el-form-item>
              <el-button
                type="primary"
                native-type="submit"
                :loading="loading"
                size="large"
                class="login-btn"
              >
                {{ loading ? '初始化中...' : '初始化系统' }}
              </el-button>
            </el-form-item>
          </el-form>
        </template>

        <template v-else>
          <FlowGuidance data-testid="login-existing-next" title="登录已有系统">
            用原有账号进入；公共电脑不要勾选「记住我」。
          </FlowGuidance>
          <el-form ref="formRef" :model="form" :rules="rules" @submit.prevent="handleLogin">
            <el-form-item prop="username">
              <el-input
                v-model="form.username"
                placeholder="用户名"
                size="large"
                :prefix-icon="UserIcon"
                @keyup.enter="handleLogin"
              />
            </el-form-item>

            <el-form-item prop="password">
              <el-input
                v-model="form.password"
                type="password"
                placeholder="密码"
                size="large"
                :prefix-icon="LockIcon"
                show-password
                @keyup.enter="handleLogin"
              />
            </el-form-item>

            <el-form-item>
              <el-checkbox v-model="rememberMe">记住我</el-checkbox>
            </el-form-item>

            <el-form-item>
              <el-button
                type="primary"
                native-type="submit"
                :loading="loading"
                size="large"
                class="login-btn"
              >
                {{ loading ? '登录中...' : '登 录' }}
              </el-button>
            </el-form-item>

            <div class="login-hint">
              账号由管理员创建。忘记密码或被锁定，请在本机运行
              <code>python backend/scripts/auth_admin.py reset-password 用户名</code>
              进行受控重置。
            </div>
          </el-form>
        </template>

        <transition name="fade">
          <div v-if="error" class="login-error">
            <el-alert :title="error" type="error" :closable="false" show-icon />
          </div>
        </transition>
      </el-card>
    </div>
  </div>
</template>

<script setup>
import FlowGuidance from '../components/FlowGuidance.vue'
import { ref, reactive, shallowRef, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { useAuthStore } from '../stores/auth'
import { useEnumsStore } from '../stores/enums'
import { User, Lock, Loading, CircleCheckFilled } from '@element-plus/icons-vue'
import api from '../api/index'

const UserIcon = shallowRef(User)
const LockIcon = shallowRef(Lock)

const router = useRouter()
const auth = useAuthStore()
const enumsStore = useEnumsStore()
const formRef = ref(null)
const loading = ref(false)
const error = ref('')
const rememberMe = ref(true)
const isReady = ref(false)
const isFirstTime = ref(false)

const form = reactive({
  username: localStorage.getItem('saved_username') || '',
  password: '',
  confirmPassword: '',
  taxpayer_type: '',
  urban_tax_rate_tier: '',
})

const rules = {
  username: [
    { required: true, message: '请输入用户名', trigger: 'blur' },
    {
      validator: (rule, value, cb) => {
        if (isFirstTime.value && (value || '').trim().length < 2) cb(new Error('用户名至少 2 个字符'))
        else cb()
      },
      trigger: 'blur',
    },
  ],
  password: [
    { required: true, message: '请输入密码', trigger: 'blur' },
    {
      // 只对首次建号校验强度；登录不拦老账号（历史口令可能不满足新策略）
      validator: (rule, value, cb) => {
        if (!isFirstTime.value) return cb()
        if ((value || '').length < 8) return cb(new Error('密码至少 8 位'))
        if (!/[A-Za-z]/.test(value) || !/\d/.test(value)) return cb(new Error('密码必须同时包含字母和数字'))
        cb()
      },
      trigger: 'blur',
    },
  ],
  confirmPassword: [
    { required: true, message: '请确认密码', trigger: 'blur' },
    {
      validator: (rule, value, cb) => {
        if (value !== form.password) cb(new Error('两次密码不一致'))
        else cb()
      },
      trigger: 'blur',
    },
  ],
  // 建账必答项（后端 InitialSetupRequest 不设默认值）：纳税人身份决定按 1% 还是 13% 计税，
  // 城建税档次决定 7%/5%/1%，均须用户显式选择，不猜默认。
  taxpayer_type: [{ required: true, message: '请选择纳税人身份', trigger: 'change' }],
  urban_tax_rate_tier: [{ required: true, message: '请选择城建税档次', trigger: 'change' }],
}

onMounted(async () => {
  if (auth.isLoggedIn) {
    const ok = await auth.checkSession()
    if (ok) {
      router.replace('/')
      return
    }
    auth.logout()
  }

  // 初始化表单的纳税人身份/城建税档次下拉取自全局枚举；
  // /enums 账本无关，登录页无账本也可加载（拦截器公开端点）。
  enumsStore.fetchEnums()

  // 检查系统是否已初始化，决定显示“初始化系统”还是登录。
  // 判据只有 can_bootstrap：存在管理员时后端永久返回 false，界面不再给任何建号入口。
  // 取不到状态就按登录页处理——宁可让用户看到登录框，也不给一条可能被绕过的建号路。
  try {
    const res = await api.get('/auth/bootstrap-status')
    isFirstTime.value = !!res.can_bootstrap
  } catch {
    // 保持登录页
  }
  isReady.value = true
})

async function handleRegister() {
  if (loading.value) return
  const valid = await formRef.value?.validate().catch(() => false)
  if (!valid) return

  loading.value = true
  error.value = ''
  try {
    await auth.register(form.username, form.password, form.taxpayer_type, form.urban_tax_rate_tier)
    // 注册是首次建账动作：整页刷新让应用带着新令牌重新引导，
    // Layout 挂载时才会把新建的账本列表加载出来（本页挂载时账本还不存在）。
    window.location.href = '/'
  } catch (e) {
    error.value = e.response?.data?.detail || e.response?.data?.error?.message || '注册失败'
  } finally {
    loading.value = false
  }
}

async function handleLogin() {
  if (loading.value) return
  const valid = await formRef.value?.validate().catch(() => false)
  if (!valid) return

  loading.value = true
  error.value = ''
  try {
    await auth.login(form.username, form.password)
    if (rememberMe.value) {
      localStorage.setItem('saved_username', form.username)
    } else {
      localStorage.removeItem('saved_username')
    }
    router.push('/')
  } catch (e) {
    const status = e.response?.status
    const detail = e.response?.data?.detail || e.response?.data?.error?.message || ''
    if (status === 429) {
      error.value = detail || '登录尝试过多，账号已临时锁定，请稍后再试'
    } else if (status === 403) {
      error.value = detail || '账号已停用，请联系管理员'
    } else {
      error.value = detail || '登录失败，请检查网络连接'
    }
  } finally {
    loading.value = false
  }
}
</script>

<style scoped>
.login-page {
  display: flex;
  justify-content: center;
  /* 建号表单比登录表单高得多（约 840px），桌面默认窗口 1280x800 装不下。
     本组件挂在 el-main 里，滚动发生在 el-main 上而不是文档上，所以：
     - 高度用 100% 而不是 100vh（vh 会按视口算，把卡片顶出可用区域）；
     - 纵向不居中，靠 .login-container 的 margin:auto：放得下时居中，
       放不下时从上沿排布，el-main 负责滚动，按钮始终可达。 */
  min-height: 100%;
  padding: 24px 0;
  box-sizing: border-box;
  background: linear-gradient(135deg, #1a1a2e 0%, #16213e 50%, #0f3460 100%);
}

.login-container {
  width: 420px;
  margin: auto;
  padding: 20px;
}

.login-brand {
  text-align: center;
  margin-bottom: 32px;
}

.login-magpie { display: block; border-radius: var(--radius-sm); }
.brand-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 72px;
  height: 72px;
  border-radius: 18px;
  background: linear-gradient(135deg, #409EFF, #337ecc);
  color: #fff;
  margin-bottom: 16px;
  box-shadow: 0 8px 24px rgba(64, 158, 255, 0.3);
}

.brand-title {
  font-size: 24px;
  font-weight: 700;
  color: #e8e8e8;
  margin: 0 0 8px 0;
  letter-spacing: 2px;
}

.brand-desc {
  font-size: 14px;
  color: #8899aa;
  margin: 0;
}

.login-card {
  border-radius: 12px;
  background: #1e2a3a !important;
  border: 1px solid #2a3a4a !important;
  padding: 8px 0;
}

.login-card :deep(.el-form-item) {
  margin-bottom: 22px;
}

.login-card :deep(.el-input__wrapper) {
  background: #162030;
  border: 1px solid #2a3a4a;
  border-radius: 8px;
  box-shadow: none;
  padding: 4px 12px;
}

.login-card :deep(.el-input__wrapper:hover) {
  border-color: #409EFF;
}

.login-card :deep(.el-input__wrapper.is-focus) {
  border-color: #409EFF;
  box-shadow: 0 0 0 1px rgba(64, 158, 255, 0.3);
}

.login-card :deep(.el-input__inner) {
  color: #e8e8e8;
  height: 42px;
}

.login-card :deep(.el-input__inner::placeholder) {
  color: #5a6a7a;
}

.login-card :deep(.el-input__prefix) {
  color: #5a6a7a;
}

.login-card :deep(.el-checkbox__label) {
  color: #8899aa;
}

.login-btn {
  width: 100%;
  height: 44px;
  font-size: 16px;
  letter-spacing: 4px;
  border-radius: 8px;
}

.login-error {
  margin-top: 8px;
}

.login-error :deep(.el-alert) {
  border-radius: 8px;
}

.login-hint {
  margin-top: 4px;
  color: #8899aa;
  font-size: 12px;
  line-height: 1.6;
  word-break: break-all;
}

.login-hint code {
  color: #a9c7e8;
  background: #162030;
  padding: 1px 4px;
  border-radius: 4px;
}

.loading-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 12px;
  padding: 40px 0;
  color: #8899aa;
}

.setup-header {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 0 0 20px 0;
  border-bottom: 1px solid #2a3a4a;
  margin-bottom: 20px;
}

.setup-title {
  font-size: 18px;
  font-weight: 600;
  color: #e8e8e8;
  margin: 0 0 4px 0;
}

.setup-desc {
  font-size: 13px;
  color: #8899aa;
  margin: 0;
}

.fade-enter-active, .fade-leave-active {
  transition: opacity 0.3s ease;
}
.fade-enter-from, .fade-leave-to {
  opacity: 0;
}

/* 桌面进入系统前是一张独立的登录页，不展示尚不能使用的业务按钮。 */
@media (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .login-page {
    min-height: 100vh;
    min-height: 100dvh;
    padding: var(--spacing-5);
    background: var(--bg-page);
  }
  .login-container {
    display: grid;
    grid-template-columns: minmax(220px, .8fr) minmax(350px, 1.2fr);
    gap: clamp(var(--spacing-5), 5vw, 72px);
    align-items: center;
    inline-size: min(100%, 860px);
    padding: clamp(var(--spacing-4), 4vw, 56px);
    border: 1px solid var(--paper-edge);
    border-radius: var(--radius-md);
    background: var(--paper-sheet);
    box-shadow: var(--paper-imprint);
  }
  .login-brand { text-align: start; margin: 0; }
  .brand-icon {
    inline-size: 92px;
    block-size: 92px;
    background: transparent;
    box-shadow: none;
    justify-content: flex-start;
  }
  .login-magpie { inline-size: 92px; block-size: 92px; }
  .brand-title, .setup-title { color: var(--text-primary); }
  .brand-title { font-size: clamp(22px, 3vw, 34px); letter-spacing: .035em; }
  .brand-desc, .setup-desc, .login-hint, .loading-state { color: var(--text-secondary); }
  .login-hint code { color: var(--primary); background: var(--bg-elevated); overflow-wrap: anywhere; }
  .login-card { background: var(--bg-card) !important; border-color: var(--border-light) !important; }
  .login-card :deep(.el-input__wrapper) { background: var(--bg-card); border-color: var(--border-color); }
  .login-card :deep(.el-input__wrapper:hover) { border-color: var(--primary); }
  .login-card :deep(.el-input__wrapper.is-focus) { border-color: var(--primary); box-shadow: 0 0 0 1px var(--primary); }
  .login-card :deep(.el-input__inner) { color: var(--text-primary); }
  .login-card :deep(.el-input__inner::placeholder),
  .login-card :deep(.el-input__prefix), .login-card :deep(.el-checkbox__label) { color: var(--text-secondary); }
  .setup-header { border-color: var(--border-light); }
  @media (max-width: 900px) {
    .login-container { max-inline-size: 480px; grid-template-columns: minmax(0,1fr); gap: var(--spacing-4); }
    .brand-icon, .login-magpie { inline-size: 64px; block-size: 64px; }
  }
}
</style>
