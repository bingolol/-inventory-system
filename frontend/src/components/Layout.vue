<template>
  <router-view v-if="route.path === '/login' && desktopVisuals" />
  <el-container v-else class="app-shell">
    <aside class="side" :class="{ collapsed }">
      <div class="side-hd">
        <div class="side-nm">
          <template v-if="desktopVisuals">
            <img class="side-mark" src="/inventory-magpie.png" alt="" width="34" height="34" />
            <span>进销存</span>
          </template>
          <template v-else>{{ collapsed ? '进' : '进销存' }}</template>
        </div>
        <div class="side-nm-sub" v-if="!collapsed && currentAccount?.name">{{ currentAccount.name }}</div>
        <div class="side-sub" v-else-if="!collapsed" :title="versionTitle">{{ versionLabel }}</div>
        <div class="side-type" v-if="!collapsed && currentAccount?.taxpayer_type === 'general'">一般纳税人</div>
        <div class="side-type" v-else-if="!collapsed && currentAccount?.taxpayer_type === 'small_scale' && currentAccount?.type !== 'personal'">小规模纳税人</div>
        <div class="side-type" v-else-if="!collapsed && currentAccount?.type !== 'personal'">身份待核实</div>
      </div>
      <div v-if="!collapsed" class="side-acct">
        <label v-if="desktopVisuals" class="side-acct-label" for="shell-account">当前账本</label>
        <el-select id="shell-account" v-model="currentAccountId" :size="desktopVisuals ? undefined : 'small'" class="acct-sl" placeholder="请选择账本" @change="onAccountChange">
          <el-option v-for="acc in accounts" :key="acc.id" :label="acc.name" :value="acc.id" />
        </el-select>
        <div class="side-acct-acts">
          <component :is="desktopVisuals ? 'button' : 'span'" class="sa-btn" :type="desktopVisuals ? 'button' : undefined" aria-label="新建账本" title="新建账本" @click="openCreateDialog">＋</component>
          <component :is="desktopVisuals ? 'button' : 'span'" class="sa-btn" :type="desktopVisuals ? 'button' : undefined" aria-label="重命名账本" title="重命名" :disabled="!accountStore.currentLedgerWritable" @click="openRenameDialog">✎</component>
          <component :is="desktopVisuals ? 'button' : 'span'" class="sa-btn" :type="desktopVisuals ? 'button' : undefined" aria-label="期间资格资料（小型微利）" title="期间资格资料（小型微利）" @click="openQualificationFacts">微</component>
          <component :is="desktopVisuals ? 'button' : 'span'" class="sa-btn" :type="desktopVisuals ? 'button' : undefined"
            v-if="authStore.isAdmin" aria-label="永久注销空账" title="永久注销严格空账" :disabled="!accountStore.currentLedgerWritable" @click="openDeleteConfirm">−</component>
          <button v-if="selectedAccountExists && currentAccount.type !== 'personal'" type="button" class="sa-btn"
            aria-label="纳税身份历史" title="查询纳税身份、生效日期和依据" @click="taxpayerHistoryVisible=true">税</button>
          <button v-if="authStore.isAdmin && canManageLifecycle" type="button" class="sa-btn"
            aria-label="管理账本状态" title="停用、封存或重新启用账本" data-testid="ledger-lifecycle-manage" @click="openLifecycle">状态</button>
        </div>
      </div>
      <nav id="shell-navigation" class="side-nav" aria-label="业务导航">
        <a v-for="item in menuItems" :key="item.key" class="si"
           :class="{ active: activeSectionKey === item.key }"
           :aria-current="activeSectionKey === item.key ? (route.path === item.path ? 'page' : 'location') : null"
           :aria-label="collapsedTitle(item)"
           :href="item.path" :title="collapsedTitle(item)"
           @click.prevent="handleMenuSelect(item.path)">
          <span class="si-ic" aria-hidden="true"><el-icon><component :is="menuIcons[item.icon]" /></el-icon></span>
          <span class="si-txt">{{ item.title }}</span>
          <span class="si-badge" v-if="!collapsed && sectionBadge(item)">{{ sectionBadge(item) }}</span>
          <span class="si-dot" v-else-if="collapsed && sectionBadge(item)"></span>
        </a>
      </nav>
      <button class="side-toggle" type="button" :title="collapsed ? '展开菜单' : '折叠菜单'"
              :aria-label="collapsed ? '展开菜单' : '折叠菜单'" :aria-expanded="!collapsed"
              aria-controls="shell-navigation" @click="toggleCollapsed">
        <el-icon><component :is="collapsed ? Expand : Fold" /></el-icon>
      </button>
    </aside>
    <el-container class="app-main">
      <el-header class="app-bar">
        <div class="app-bar-left">
          <h2 class="app-bar-title">{{ currentTitle }}</h2>
          <span class="app-bar-desc" v-if="currentDesc">{{ currentDesc }}</span>
        </div>
        <div class="app-bar-right">
          <el-button link class="admin-entry" aria-label="管理维护" data-testid="admin-entry" @click="router.push('/admin')">
            <el-icon><Setting /></el-icon><span v-if="desktopVisuals">管理维护</span><template v-else> 管理维护</template>
          </el-button>
          <el-dropdown trigger="click" @command="handleUserCommand">
            <span class="user-dropdown-trigger">
              <span class="user-avatar">{{ username.charAt(0).toUpperCase() }}</span>
              <span class="user-name">{{ username }}</span>
              <el-icon><ArrowDown /></el-icon>
            </span>
            <template #dropdown>
              <el-dropdown-menu>
                <el-dropdown-item command="change-password">🔑 修改密码</el-dropdown-item>
                <el-dropdown-item divided command="logout">🚪 退出登录</el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
          <span class="app-bar-date"><span v-if="desktopVisuals" class="app-bar-date-label">今天</span>{{ currentDate }}</span>
        </div>
      </el-header>
      <el-main class="app-body">
        <TaxGuideReturn />
        <SectionNav />
        <el-alert v-if="authStore.isLoggedIn && accountStore.originalLedgerNotice"
          :title="accountStore.originalLedgerNotice.message" type="warning" show-icon
          data-testid="original-ledger-notice" @close="accountStore.originalLedgerNotice = null" />
        <el-alert v-if="authStore.isLoggedIn && selectedAccountExists && !accountStore.currentLedgerWritable"
          data-testid="ledger-readonly-banner" :title="lifecycleNotice" type="warning" show-icon :closable="false">
          <el-button size="small" @click="loadAccounts">重新核实账本状态</el-button>
        </el-alert>
        <router-view v-if="route.path === '/login' || (selectedAccountExists && !accountStore.connectionError)" :key="ledgerViewKey" />
        <el-alert v-else-if="accountStore.connectionError" :title="accountStore.connectionError" type="error" :closable="false" show-icon />
        <el-empty v-else :description="desktopVisuals ? '请明确选择要操作的账本，选择后再开始处理业务。' : '请在左侧明确选择要操作的账本，选择后再开始处理业务。'" />
      </el-main>
    </el-container>
  </el-container>

  <el-dialog v-model="renameDialogVisible" title="账本设置" width="420px">
    <el-form label-width="90px">
      <el-form-item label="账本名称">
        <el-input v-model="renameForm.name" placeholder="请输入账本名称" maxlength="50" show-word-limit />
      </el-form-item>
      <!-- GT-D10：小型微利两项法定条件的补录入口（存量账本没有这个入口就无法享受 5%） -->
      <el-form-item label="从业人数">
        <el-input-number v-model="renameForm.employee_count" :min="0" :step="1" controls-position="right" placeholder="人（含劳务派遣）" />
      </el-form-item>
      <el-form-item label="资产总额">
        <el-input-number v-model="renameForm.total_assets" :min="0" :step="10000" controls-position="right" placeholder="元" />
      </el-form-item>
      <div class="settings-hint">参考值，不作为期间资格依据；期间资格请维护所属期资格事实（侧栏「微」入口）。仅用于展示当前参考配置，已录入只能修改，不能清空回未采集。</div>
    </el-form>
    <template #footer>
      <el-button @click="renameDialogVisible = false">取消</el-button>
      <el-button type="primary" :loading="renameLoading" @click="handleRename">确定</el-button>
    </template>
  </el-dialog>

  <el-dialog v-model="createDialogVisible" title="新建账本" width="440px">
    <FlowGuidance data-testid="book-create-next" title="新建是另起一个账本，不是切换已有账本" check>
      先核对所需类型和名称；已有账本请取消、用左侧下拉切换。
    </FlowGuidance>
    <el-form label-width="100px">
      <el-form-item label="账本名称"><el-input v-model="createForm.name" placeholder="如：XX公司" maxlength="50" show-word-limit /></el-form-item>
      <!-- 账本类型（公司/个人/个体工商户）取自 /api/enums 的 account_kind，不在页面另抄一份 -->
      <el-form-item label="账本类型">
        <el-radio-group v-model="createForm.type">
          <el-radio v-for="option in enumsStore.accountKindOptions" :key="option.value" :value="option.value">{{ option.label }}</el-radio>
        </el-radio-group>
      </el-form-item>
      <el-form-item :label="createForm.type === 'individual_business' ? '增值税身份' : '纳税人类型'" v-if="createForm.type !== 'personal'"><el-radio-group v-model="createForm.taxpayer_type"><el-radio value="small_scale">小规模纳税人</el-radio><el-radio value="general">一般纳税人</el-radio></el-radio-group></el-form-item>
      <!-- 个体工商户的征收方式与申报周期：经营者按实际登记选择，系统不按进货有无发票推断 -->
      <el-form-item label="征收方式" v-if="createForm.type === 'individual_business'">
        <el-radio-group v-model="createForm.income_tax_method">
          <el-radio v-for="option in enumsStore.incomeTaxMethodOptions" :key="option.value" :value="option.value">{{ option.label }}</el-radio>
        </el-radio-group>
      </el-form-item>
      <el-form-item label="申报周期" v-if="createForm.type === 'individual_business'">
        <el-radio-group v-model="createForm.vat_filing_cycle">
          <el-radio v-for="option in enumsStore.vatFilingCycleOptions" :key="option.value" :value="option.value">{{ option.label }}</el-radio>
        </el-radio-group>
      </el-form-item>
      <!-- 城建税档次决定附加税税率（backend/enums.py 的 urban_tax_rate_tier 是真相源）：
           取决于经营地，系统不替用户判定，未选则不允许创建。 -->
      <el-form-item label="城建税档次">
        <el-radio-group v-model="createForm.urban_tax_rate_tier">
          <el-radio value="city">市区（7%）</el-radio>
          <el-radio value="county">县城、镇（5%）</el-radio>
          <el-radio value="other">其他地区（1%）</el-radio>
        </el-radio-group>
      </el-form-item>
      <!-- GT-D10：小型微利除利润外还有从业人数≤300、资产总额≤5000万两项法定条件；
           按实际采集，留空则不享受小微优惠（系统不代填 0）。 -->
      <template v-if="createForm.type !== 'personal'">
        <el-form-item label="从业人数">
          <el-input-number v-model="createForm.employee_count" :min="0" :step="1" controls-position="right" placeholder="人（含劳务派遣）" />
        </el-form-item>
        <el-form-item label="资产总额">
          <el-input-number v-model="createForm.total_assets" :min="0" :step="10000" controls-position="right" placeholder="元" />
        </el-form-item>
        <div class="settings-hint">参考值，不作为期间资格依据；期间资格请维护所属期资格事实。</div>
      </template>
    </el-form>
    <template #footer>
      <el-button @click="createDialogVisible = false">取消</el-button>
      <el-button type="primary" :loading="createLoading" @click="handleCreate">创建</el-button>
    </template>
  </el-dialog>

  <el-dialog v-model="lifecycleVisible" title="管理账本状态" width="min(480px, calc(100vw - 32px))" data-testid="ledger-lifecycle-dialog">
    <p>账本：{{ lifecycleTarget?.name }}。当前状态：{{ lifecycleLabel(lifecycleTarget?.state) }}。</p>
    <FlowGuidance title="状态变更不删除历史账" check>
      停用或封存后只可查询，旧表单和旧批准失效；重新启用只为今后的新操作授权，不恢复旧请求。
    </FlowGuidance>
    <el-form label-width="85px">
      <el-form-item label="新状态">
        <el-radio-group v-model="lifecycleForm.state" data-testid="ledger-lifecycle-state">
          <el-radio v-for="state in lifecycleOptions" :key="state" :value="state">{{ lifecycleLabel(state) }}</el-radio>
        </el-radio-group>
      </el-form-item>
      <el-form-item label="变更理由">
        <el-input v-model="lifecycleForm.reason" type="textarea" data-testid="ledger-lifecycle-reason" placeholder="填写实际原因" />
      </el-form-item>
      <el-checkbox v-if="lifecycleForm.state==='active'" v-model="lifecycleForm.confirm_reenable" data-testid="ledger-lifecycle-reenable">
        明确重新启用，旧操作和旧批准不会恢复
      </el-checkbox>
    </el-form>
    <template #footer>
      <el-button @click="lifecycleVisible=false">取消</el-button>
      <el-button type="primary" :loading="lifecycleBusy" :disabled="!lifecycleReady" data-testid="ledger-lifecycle-submit" @click="submitLifecycle">确认变更状态</el-button>
    </template>
  </el-dialog>

  <TaxpayerIdentityHistory v-if="taxpayerHistoryVisible" :key="'taxpayer-' + ledgerViewKey"
    @close="taxpayerHistoryVisible=false" @changed="loadAccounts" />
  <ConfirmDialog ref="confirmDialogRef" :key="'confirm-' + ledgerViewKey" />

  <!-- 期间资格资料（小型微利）：按所属期维护资格事实行，资格状态调共用取数入口展示 -->
  <QualificationFacts ref="qualificationFactsRef" :key="'qualification-' + ledgerViewKey" />

  <!-- 修改密码对话框：首次登录/管理员重置后的临时密码必须在这里改掉 -->
  <el-dialog
    v-model="pwdDialogVisible"
    :title="forcedPasswordChange ? '首次登录必须修改密码' : '修改密码'"
    width="400px"
    :close-on-click-modal="false"
    :close-on-press-escape="!forcedPasswordChange"
    :show-close="!forcedPasswordChange"
  >
    <el-alert
      v-if="forcedPasswordChange"
      title="当前使用的是管理员设置的临时密码，修改后才能继续使用系统。"
      type="warning"
      :closable="false"
      show-icon
      style="margin-bottom: 14px;"
    />
    <FlowGuidance :title="forcedPasswordChange ? '改掉临时密码后才能继续' : '这里只修改自己的登录密码'" check>
      输入当前密码再定新密码。密码不写进账本；请不要填到业务备注或发给其他人。
    </FlowGuidance>
    <el-form ref="pwdFormRef" :model="pwdForm" :rules="pwdRules" label-width="90px">
      <el-form-item label="当前密码" prop="old_password">
        <el-input v-model="pwdForm.old_password" type="password" show-password />
      </el-form-item>
      <el-form-item label="新密码" prop="new_password">
        <el-input v-model="pwdForm.new_password" type="password" show-password placeholder="至少8位，含字母和数字" />
      </el-form-item>
      <el-form-item label="确认新密码" prop="confirm">
        <el-input v-model="pwdForm.confirm" type="password" show-password />
      </el-form-item>
    </el-form>
    <template #footer>
      <el-button v-if="!forcedPasswordChange" @click="pwdDialogVisible = false">取消</el-button>
      <el-button type="primary" :loading="pwdLoading" @click="handleChangePassword">确认修改</el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import FlowGuidance from './FlowGuidance.vue'
import { useDesktopVisuals } from '../composables/useDesktopVisuals'
import { computed, ref, reactive, watch, onMounted, onUnmounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import accountsApi from '../api/accounts'
import productsApi from '../api/products'
import { useAccountStore } from '../stores/account'
import { useAuthStore } from '../stores/auth'
import { useEnumsStore } from '../stores/enums'
import { companyMenu, personalMenu, filterMenuByRole, sectionOfPath } from '../composables/menuConfig'
import { useAccountManagement } from '../composables/useAccountManagement'
import { menuIcons } from '../constants/menuIcons'
import ConfirmDialog from './ConfirmDialog.vue'
import TaxpayerIdentityHistory from './TaxpayerIdentityHistory.vue'
import TaxGuideReturn from './TaxGuideReturn.vue'
import SectionNav from './SectionNav.vue'
import QualificationFacts from './QualificationFacts.vue'
import { ArrowDown, Fold, Expand, Setting } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import api from '../api/index'
import intakeApi, { INTAKE_CHANGED_EVENT } from '../api/intake'
import { handleError } from '../utils/errorHandler'
import { isLoginPath, shouldLoadLayoutData } from '../utils/authPath'
import { lastKnownVersion } from '../api/instanceConnection'

const accountStore = useAccountStore()
const authStore = useAuthStore()
const enumsStore = useEnumsStore()
const confirmDialogRef = ref(null)
const route = useRoute()
const router = useRouter()

// 版本号来自后端构建时写入的 build_version（含提交号与日期），
// 不在前端另写一份：界面上显示的版本必须与实际运行的代码一致。
const serviceVersion = ref(lastKnownVersion())
const versionLabel = computed(() => serviceVersion.value?.version || '版本未知')
const versionTitle = computed(() => {
  const info = serviceVersion.value
  if (!info) return '尚未读取到服务版本'
  const dirty = info.dirty ? '（工作区有未提交改动）' : ''
  return `提交 ${info.commit}\n构建于 ${info.built_at || info.build_date}${dirty}`
})

const username = computed(() => authStore.username || '用户')

// ── 修改密码 ──
const pwdDialogVisible = ref(false)
const forcedPasswordChange = ref(false)
const pwdLoading = ref(false)
const pwdFormRef = ref(null)
const pwdForm = reactive({ old_password: '', new_password: '', confirm: '' })
const pwdRules = {
  old_password: [{ required: true, message: '请输入当前密码', trigger: 'blur' }],
  new_password: [
    { required: true, message: '请输入新密码', trigger: 'blur' },
    { min: 8, message: '新密码至少8位', trigger: 'blur' },
    {
      validator: (rule, value, cb) => (/[A-Za-z]/.test(value || '') && /\d/.test(value || ''))
        ? cb()
        : cb(new Error('新密码必须同时包含字母和数字')),
      trigger: 'blur',
    },
  ],
  confirm: [
    { required: true, message: '请确认新密码', trigger: 'blur' },
    { validator: (rule, value, cb) => value === pwdForm.new_password ? cb() : cb(new Error('两次密码不一致')), trigger: 'blur' },
  ],
}

function openPasswordDialog(forced = false) {
  pwdForm.old_password = ''
  pwdForm.new_password = ''
  pwdForm.confirm = ''
  pwdFormRef.value?.clearValidate()
  forcedPasswordChange.value = forced
  pwdDialogVisible.value = true
}

async function handleChangePassword() {
  const valid = await pwdFormRef.value?.validate().catch(() => false)
  if (!valid) return
  pwdLoading.value = true
  try {
    await api.post('/auth/change-password', { old_password: pwdForm.old_password, new_password: pwdForm.new_password })
    ElMessage.success('密码修改成功，请用新密码重新登录')
    pwdDialogVisible.value = false
    authStore.logout()
    router.push('/login')
  } catch (e) {
    handleError(e, { defaultMsg: '修改密码失败' })
  } finally {
    pwdLoading.value = false
  }
}

function handleUserCommand(cmd) {
  if (cmd === 'change-password') {
    openPasswordDialog(false)
  } else if (cmd === 'logout') {
    authStore.logout()
    router.push('/login')
  }
}

const currentTitle = computed(() => route.meta.title ?? '仪表盘')
const currentDesc = computed(() => route.meta.desc ?? '')

// ── 侧栏折叠：状态记忆在本机 ──
const COLLAPSE_KEY = 'sidebar-collapsed'
const collapsed = ref(localStorage.getItem(COLLAPSE_KEY) === '1')
const toggleCollapsed = () => {
  collapsed.value = !collapsed.value
  localStorage.setItem(COLLAPSE_KEY, collapsed.value ? '1' : '0')
}

// 高亮：当前路由属于哪个一级入口（sectionOfPath 取最长前缀，二级页也点亮对应一级）
const activeSectionKey = computed(() => sectionOfPath(route.path, menuItems.value)?.key ?? null)

// ── 徽标：入口的 badge 字段声明数据源，目前只有资料收件箱的待整理（pending）份数 ──
const intakePending = ref(0)
const refreshIntakeBadge = async () => {
  // P1-2：登录页不发起鉴权请求，否则 401 会触发跳转死循环
  if (!shouldLoadLayoutData(route.path, authStore.isLoggedIn)) {
    intakePending.value = 0
    return
  }
  try {
    const data = await intakeApi.listIntakes({ status: 'pending', skip: 0, limit: 1 })
    intakePending.value = data?.total ?? 0
  } catch {
    intakePending.value = 0
  }
}
// 徽标：收件箱一级入口显示待整理份数；其余入口不显示
const sectionBadge = (section) => section.key === 'inbox' ? intakePending.value : 0
const collapsedTitle = (section) => {
  if (!collapsed.value) return null
  const pending = sectionBadge(section)
  return pending > 0 ? `${section.title}（待整理 ${pending} 份）` : section.title
}

const desktopVisuals = useDesktopVisuals()
const currentDate = ref('')
const accounts = computed(()=>accountStore.accounts)

const currentAccountId = computed({
  get: () => Number(accountStore.currentAccountId) || undefined,
  set: (val) => accountStore.setCurrentAccount(val)
})
const currentAccount = computed(() => accountStore.currentAccount)
const selectedAccountExists = computed(() => Boolean(accountStore.currentAccount.ledger_uid))
const ledgerViewKey=computed(()=>JSON.stringify([accountStore.instanceId,accountStore.currentAccountId,authStore.username,accountStore.currentLedgerUid,accountStore.currentLedgerRevision,
  accountStore.currentLedgerState,accountStore.currentLedgerGrant,accountStore.selectionRevision,authStore.sessionRevision]))
const lifecycleLabel=state=>({active:'启用',disabled:'停用',archived:'封存'})[state] || '状态待核'
const lifecycleNotice=computed(()=>!accountStore.currentLedgerGrant?'当前登录的成员授权尚未核实；请重新读取或选择账本，暂不能读取业务或批准。':accountStore.currentLedgerState==='disabled'?'该账本已停用，只能查询，不能入账或批准。'
  :accountStore.currentLedgerState==='archived'?'该账本已封存，只能查询历史，不能入账或批准。':'账本生命周期尚未核实，可以查询，暂不能写入或批准。')
const allowedTransitions={active:['disabled','archived'],disabled:['archived','active'],archived:['active']}
const canManageLifecycle=computed(()=>selectedAccountExists.value && Number.isInteger(accountStore.currentLedgerRevision) &&
  accountStore.currentLedgerRevision>0 && accountStore.currentLedgerGrant && Boolean(allowedTransitions[accountStore.currentLedgerState]))
const taxpayerHistoryVisible=ref(false)
const lifecycleVisible=ref(false),lifecycleBusy=ref(false),lifecycleTarget=ref(null)
const lifecycleForm=reactive({state:'',reason:'',confirm_reenable:false})
const lifecycleOptions=computed(()=>allowedTransitions[lifecycleTarget.value?.state]||[])
const lifecycleReady=computed(()=>authStore.isAdmin&&lifecycleOptions.value.includes(lifecycleForm.state)&&Boolean(lifecycleForm.reason.trim())&&
  (lifecycleForm.state!=='active'||lifecycleForm.confirm_reenable)&&!lifecycleBusy.value)
function sameLifecycleTarget(target){
  return target&&target.uid===accountStore.currentLedgerUid&&target.revision===accountStore.currentLedgerRevision&&target.grant===accountStore.currentLedgerGrant&&
    target.instance===accountStore.instanceId&&target.session===authStore.sessionRevision
}
function openLifecycle(){
  if(!authStore.isAdmin||!canManageLifecycle.value)return
  const row=currentAccount.value
  lifecycleTarget.value={id:row.id,name:row.name,uid:row.ledger_uid,state:row.lifecycle_state,
    revision:row.lifecycle_revision,grant:row.membership_generation,instance:accountStore.instanceId,session:authStore.sessionRevision}
  Object.assign(lifecycleForm,{state:'',reason:'',confirm_reenable:false})
  lifecycleVisible.value=true
}
async function submitLifecycle(){
  const target=lifecycleTarget.value
  if(!lifecycleReady.value||!sameLifecycleTarget(target))return
  const state=lifecycleForm.state,args={state,reason:lifecycleForm.reason.trim(),
    ...(state==='active'?{confirm_reenable:true}:{})}
  lifecycleBusy.value=true
  try{
    await accountsApi.changeLifecycle(target.id,args,{
      _boundAccountId:String(target.id),_boundLedgerUid:target.uid,_boundLedgerRevision:target.revision,_boundLedgerGrant:target.grant,
      _boundInstanceId:target.instance,_boundAuthSession:target.session,
    })
    if(!sameLifecycleTarget(target))return
    lifecycleVisible.value=false
    const refreshed=await loadAccounts()
    if(authStore.sessionRevision!==target.session || accountStore.instanceId!==target.instance)return
    const actual=accountStore.accounts.find(row=>row.ledger_uid===target.uid)
    if(refreshed && actual?.lifecycle_state===state && actual.lifecycle_revision>target.revision){
      ElMessage.success('账本状态已变更为'+lifecycleLabel(state))
    }else ElMessage.warning('变更已提交，状态待重新核实；不要重复提交旧操作')
  }catch(e){
    if(authStore.sessionRevision===target.session&&accountStore.instanceId===target.instance){handleError(e,{defaultMsg:'状态变更失败，请核对当前账本'});await loadAccounts()}
  }finally{lifecycleBusy.value=false}
}
watch(()=>lifecycleForm.state,()=>{lifecycleForm.confirm_reenable=false})
watch(ledgerViewKey,()=>{lifecycleVisible.value=false;taxpayerHistoryVisible.value=false;enumsStore.fetchEnums(true)},{flush:'sync'})

const menuItems = computed(() => {
  // 个人流水账只有收支流水；公司账本与个体工商户共用业务菜单（进销存、报表、税务）
  const base = currentAccount.value?.type === 'personal' ? personalMenu : companyMenu
  return filterMenuByRole(base, authStore.role)
})

const updateDate = () => { currentDate.value = new Date().toLocaleDateString('zh-CN', { year: 'numeric', month: '2-digit', day: '2-digit', weekday: 'short' }) }

let accountLoadRevision=0
const loadAccounts = async () => {
  if (!authStore.isLoggedIn || route.path === '/login') return false
  const request=++accountLoadRevision,session=authStore.sessionRevision,instance=accountStore.instanceId
  const current=()=>request===accountLoadRevision&&session===authStore.sessionRevision&&authStore.isLoggedIn&&route.path!=='/login'&&(!instance||instance===accountStore.instanceId)
  try {
    const rows=await accountsApi.getAccounts()
    if(!current())return false
    accountStore.setAccounts(rows)
    return true
  } catch (e) { if(current())handleError(e, { defaultMsg: '加载账本列表失败，请刷新页面重试' });return false }
}

// P1-2：登录页零鉴权加载；登录成功路由进业务页后再补一次，避免首屏 401 循环
let layoutDataReady = false
const ensureLayoutData = () => {
  if (!shouldLoadLayoutData(route.path, authStore.isLoggedIn)) return
  if (layoutDataReady) return
  layoutDataReady = true
  loadAccounts()
  enumsStore.fetchEnums()
}
// 已绑定实例改变时撤销旧列表请求，并重新发现当前实例；首次空绑定由正在进行的发现完成。
watch(()=>accountStore.instanceId,(instance,previous)=>{
  if(!previous || previous===instance)return
  ++accountLoadRevision
  layoutDataReady=false
  ensureLayoutData()
},{flush:'sync'})
watch(() => route.path, (path) => {
  if (isLoginPath(path)) {
    ++accountLoadRevision
    layoutDataReady = false
    accountStore.setAccounts([])
  } else {
    ensureLayoutData()
  }
  refreshIntakeBadge()
})

const handleMenuSelect = (index) => { if (index !== route.path) router.push(index) }

const onAccountChange = (id) => {
  const acc = accounts.value.find(a => a.id === id)
  if (acc && !acc.ledger_uid) {
    ElMessage.error('当前服务无法提供账本身份。请更新软件并重新选择账本。')
    return
  }
  if (acc?.type === 'personal' && !route.path.startsWith('/personal') && route.path !== '/logs') router.push('/personal')
  else if (acc?.type !== 'personal' && route.path === '/personal') router.push('/')
}

const { renameDialogVisible, renameForm, renameLoading, openRenameDialog, handleRename, createDialogVisible, createForm, createLoading, openCreateDialog, handleCreate, openDeleteConfirm } = useAccountManagement({ accounts, accountStore, onAccountsChanged: loadAccounts })

watch(ledgerViewKey,()=>{renameDialogVisible.value=false;createDialogVisible.value=false})

// 期间资格资料（小型微利）：独立面板，不在账本设置里判优惠
const qualificationFactsRef = ref(null)
const openQualificationFacts = () => qualificationFactsRef.value?.open()

// GT-D10：月结/申报页发现小微资格未确认时，请求打开本页的账本设置补录
watch(() => accountStore.settingsRequested, () => { openRenameDialog() })

let dateTimer
let versionTimer
onMounted(() => {
  updateDate(); ensureLayoutData(); dateTimer = setInterval(updateDate, 60000)
  refreshIntakeBadge()
  window.addEventListener(INTAKE_CHANGED_EVENT, refreshIntakeBadge)
  window.addEventListener('ledger-authority-refresh',loadAccounts)
  // 临时密码（管理员建号/重置）必须先改密才能继续使用
  if (authStore.mustChangePassword) openPasswordDialog(true)
  // 版本在首次健康核对后才有值；挂载时可能还没回来，短暂轮询直到拿到
  const syncVersion = () => {
    const info = lastKnownVersion()
    if (info) serviceVersion.value = info
  }
  syncVersion()
  versionTimer = setInterval(() => {
    syncVersion()
    if (serviceVersion.value) clearInterval(versionTimer)
  }, 1000)
})
// App.vue 始终挂载 Layout：在 /login 时 Layout 已 mount，登录后 router.push('/')
// 不会再触发 onMounted，所以必须监听标记翻转来补开弹窗，否则临时密码可绕过强制改密。
watch(() => authStore.mustChangePassword, (val) => {
  if (val && !pwdDialogVisible.value) openPasswordDialog(true)
})
onUnmounted(() => {
  ++accountLoadRevision
  clearInterval(dateTimer)
  clearInterval(versionTimer)
  window.removeEventListener(INTAKE_CHANGED_EVENT, refreshIntakeBadge)
  window.removeEventListener('ledger-authority-refresh',loadAccounts)
})
// App.vue 始终挂载 Layout：在 /login 时 Layout 已 mount，登录后 router.push('/')
// 不会再触发 onMounted，所以必须监听标记翻转来补开弹窗，否则临时密码可绕过强制改密。
watch(() => authStore.mustChangePassword, (val) => {
  if (val && !pwdDialogVisible.value) openPasswordDialog(true)
})
onUnmounted(() => {
  clearInterval(dateTimer)
  window.removeEventListener(INTAKE_CHANGED_EVENT, refreshIntakeBadge)
})
</script>

<style scoped>
@media not all and (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .settings-hint { font-size:12px; color:var(--text-placeholder); line-height:1.6; margin-top:-4px; }
  .app-shell { height: 100vh; overflow: hidden; }
  /* Sidebar — Claude 暖米色浅色侧栏 */
  .side {
    width: 200px; flex-shrink: 0;
    background: var(--sidebar-bg); border-right: 1px solid var(--sidebar-border);
    display: flex; flex-direction: column; overflow-y: auto;
    transition: width 0.2s ease;
  }
  .side-hd { padding: 20px 16px 14px; border-bottom: 1px solid var(--sidebar-border); }
  .side-nm { font-size: 16px; font-weight: 800; color: var(--sidebar-primary); font-family: var(--font-display); letter-spacing: 0.5px; }
  .side-nm-sub { font-size: 12px; color: var(--sidebar-foreground); margin-top: 2px; }
  .side-sub { font-size: 11px; color: var(--sidebar-foreground); opacity: 0.6; margin-top: 1px; }
  .side-type { font-size: 10px; color: var(--sidebar-primary); opacity: 0.8; margin-top: 1px; font-weight: 600; }
  .side-acct { padding: 8px 10px; border-bottom: 1px solid var(--sidebar-border); }
}

@media (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .settings-hint { font-size: 12px; color: var(--text-placeholder); line-height: 1.6; margin-top: -4px; }
  .app-shell { height: 100vh; height: 100dvh; overflow: hidden; }
  .app-main { min-width: 0; min-height: 0; }
  .side {
    width: 226px;
    flex: none;
    background: var(--sidebar-bg);
    color: var(--sidebar-foreground);
    border-right: 1px solid var(--sidebar-border);
    display: flex;
    flex-direction: column;
    transition: width var(--transition-base);
  }
  .side-hd { padding: 24px 18px 16px; border-bottom: 1px solid var(--sidebar-border); }
  .side-nm { display: flex; align-items: center; gap: 10px; font-size: 18px; font-weight: 700; letter-spacing: .07em; }
  .side-mark { display: block; flex: none; object-fit: contain; border-radius: 4px; }
  .side-nm-sub { font-size: 13px; margin-top: 12px; overflow-wrap: anywhere; }
  .side-sub { font-size: 12px; color: var(--sidebar-muted); margin-top: 5px; }
  .side-type { width: fit-content; font-size: 11px; margin-top: 4px; color: var(--sidebar-muted); letter-spacing: .04em; }
  .side-acct { padding: 12px 14px 14px; border-bottom: 1px solid var(--sidebar-border); min-width: 0; }
  .side-acct-label { display: block; font-size: 11px; font-weight: 600; color: var(--sidebar-muted); letter-spacing: .12em; margin-bottom: 5px; }
}

.side-acct-acts { display: flex; gap: 4px; margin-top: 6px; }

@media not all and (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .sa-btn { flex:1; display:flex; align-items:center; justify-content:center; padding:3px 0; border:1px solid var(--sidebar-border); border-radius:8px; font-size:13px; color:var(--sidebar-foreground); cursor:pointer; background:transparent; }
  .sa-btn:hover { background:var(--sidebar-accent); color:var(--sidebar-primary); border-color:var(--sidebar-border); }
}

@media (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .sa-btn, .side-toggle {
    display: flex;
    align-items: center;
    justify-content: center;
    border: 1px solid var(--sidebar-border);
    border-radius: 6px;
    background: transparent;
    color: var(--sidebar-foreground);
    cursor: pointer;
    min-height: 32px;
  }
  .sa-btn { flex: 1; font: inherit; font-size: 13px; }
  .sa-btn:hover, .side-toggle:hover { background: var(--sidebar-accent); }
}

.acct-sl { width: 100%; }

@media not all and (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .side-nav { padding: 4px 6px; flex: 1; overflow-y: auto; }
  .sgt { font-size: 10px; font-weight: 600; color: var(--sidebar-foreground); opacity: 0.5; padding: 10px 10px 3px; letter-spacing: 1px; text-transform: uppercase; display: flex; align-items: center; gap: 4px; }
  .sgt-ic { font-size: 12px; }
  .si { display: flex; align-items: center; gap: 8px; padding: 6px 10px; border-radius: 8px; font-size: 13px; color: var(--sidebar-foreground); cursor: pointer; text-decoration: none; margin: 1px 0; border-left: 3px solid transparent; }
  .si:hover { background: var(--sidebar-accent); color: var(--sidebar-primary); }
  .si.active { background: var(--sidebar-accent); color: var(--sidebar-primary); font-weight: 700; border-left-color: var(--sidebar-primary); }
  .si-ic { font-size: 15px; width: 18px; display: inline-flex; align-items: center; justify-content: center; }
  .si-badge { margin-left: auto; min-width: 16px; height: 16px; line-height: 16px; padding: 0 4px; border-radius: 8px; background: var(--danger); color: #fff; font-size: 10px; font-weight: 700; text-align: center; }
  .si-dot { margin-left: auto; width: 6px; height: 6px; border-radius: 50%; background: var(--danger); flex-shrink: 0; }
  .side-toggle { margin: 8px 10px; display: flex; align-items: center; justify-content: center; padding: 5px 0; border: 1px solid var(--sidebar-border); border-radius: 8px; background: transparent; color: var(--sidebar-foreground); cursor: pointer; }
  .side-toggle:hover { background: var(--sidebar-accent); color: var(--sidebar-primary); }
  /* 折叠态：只留图标竖条，悬停看 tooltip */
  .side.collapsed { width: 56px; }
  .side.collapsed .side-hd { padding: 16px 0 10px; text-align: center; }
  .side.collapsed .side-acct { display: none; }
  .side.collapsed .side-nav { padding: 4px 4px; }
  .side.collapsed .si { justify-content: center; padding: 8px 0; }
  .side.collapsed .si-txt { display: none; }
  .side.collapsed .sgt { display: none; }
  .side.collapsed .sg { border-top: 1px dashed var(--sidebar-border); margin-top: 4px; padding-top: 4px; }
  /* Header — 暖白顶栏 + 品牌色底边 */
  .app-bar {
    background: var(--bg-card); border-bottom: 2px solid var(--primary);
    display: flex; align-items: center; justify-content: space-between;
    padding: 0 24px; height: 48px !important; position: sticky; top: 0; z-index: 100;
  }
  .app-bar-left { display: flex; align-items: center; gap: 10px; }
  .app-bar-title { font-size: 15px; font-weight: 700; color: var(--primary); }
  .app-bar-desc { font-size: 12px; color: var(--text-placeholder); }
  .app-bar-date { font-size: 12px; color: var(--text-secondary); background: var(--primary-light); padding: 2px 12px; border-radius: 8px; border: 1px solid var(--primary-lighter); font-weight: 500; }
  /* User dropdown */
  .user-dropdown-trigger { display: flex; align-items: center; gap: 6px; cursor: pointer; padding: 4px 10px; border-radius: 8px; margin-right: 12px; }
  .user-dropdown-trigger:hover { background: var(--primary-light); }
  .user-avatar { display: inline-flex; align-items: center; justify-content: center; width: 28px; height: 28px; border-radius: 50%; background: var(--primary); color: #fff; font-size: 13px; font-weight: 700; }
  .user-name { font-size: 13px; font-weight: 600; color: var(--text-primary); }
  /* Content — Claude 暗色背景 */
  .app-body { padding: 24px; overflow-y: auto; background: var(--bg-page); }
  /* Scrollbar */
  .side::-webkit-scrollbar { width: 4px; }
  .side::-webkit-scrollbar-thumb { background: var(--sidebar-border); border-radius: 4px; }
  .app-body::-webkit-scrollbar { width: 6px; }
  .app-body::-webkit-scrollbar-thumb { background: var(--border-lighter); border-radius: 4px; }
}

@media (min-width: 761px) and (hover: hover) and (pointer: fine) {
  .side-nav { padding: 12px 10px; flex: 1; overflow-y: auto; }
  .si {
    display: flex;
    align-items: center;
    gap: 9px;
    min-height: 44px;
    padding: 6px 10px;
    border: 1px solid transparent;
    border-radius: 6px;
    font-size: 14px;
    color: var(--sidebar-foreground);
    text-decoration: none;
    margin-bottom: 4px;
  }
  .si:hover { background: var(--sidebar-accent); }
  .si.active { background: var(--sidebar-primary); color: var(--action-contrast); font-weight: 700; border-color: var(--sidebar-active-edge); }
  .si.active::before { content: ''; width: 5px; height: 5px; border: 1px solid currentColor; border-radius: 50%; }
  .si-ic { font-size: 16px; width: 20px; flex: none; display: inline-flex; align-items: center; justify-content: center; }
  .si-badge { margin-left: auto; min-width: 18px; line-height: 18px; padding: 0 5px; border-radius: 4px; background: var(--danger-light); color: var(--danger); font-size: 11px; font-weight: 700; text-align: center; }
  .si-dot { position: absolute; top: 7px; right: 6px; width: 6px; height: 6px; border-radius: 50%; background: var(--sidebar-notice); }
  .side-toggle { flex: none; margin: 10px 14px 14px; }
  .side :is(a, button):focus-visible { outline: 2px solid var(--sidebar-focus); outline-offset: 2px; }
  .side.collapsed { width: 60px; }
  .side.collapsed .side-hd { padding: 16px 0; }
  .side.collapsed .side-nm { justify-content: center; }
  .side.collapsed .side-nm span, .side.collapsed .side-acct, .side.collapsed .si-txt { display: none; }
  .side.collapsed .side-nav { padding: 8px 6px; }
  .side.collapsed .si { position: relative; justify-content: center; padding: 6px 0; }
  .side.collapsed .si.active::before { display: none; }
  .side.collapsed .side-toggle { margin-inline: 9px; }
  .app-bar {
    background: var(--bg-card);
    border-bottom: 1px solid var(--border-color);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 0 24px;
    height: 56px !important;
    position: sticky;
    top: 0;
    z-index: 100;
  }
  .app-bar-left, .app-bar-right { display: flex; align-items: center; gap: 12px; min-width: 0; }
  .app-bar-title { font-size: 14px; font-weight: 700; color: var(--text-primary); white-space: nowrap; }
  .app-bar-desc { font-size: 12px; color: var(--text-secondary); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .app-bar-date { font-size: 12px; color: var(--text-secondary); background: var(--bg-elevated); padding: 3px 10px; border-radius: 4px; border: 1px solid var(--border-light); white-space: nowrap; }
  .app-bar-date-label { display: none; }
  .admin-entry { color: var(--text-regular); gap: 4px; }
  .user-dropdown-trigger { display: flex; align-items: center; gap: 6px; cursor: pointer; padding: 4px 6px; border-radius: 6px; min-height: 36px; }
  .user-dropdown-trigger:hover { background: var(--bg-hover); }
  .user-dropdown-trigger:focus-visible { outline: 2px solid var(--primary); outline-offset: 2px; }
  .user-avatar { display: inline-grid; place-items: center; width: 28px; height: 28px; flex: none; border-radius: 6px; background: var(--primary-light); color: var(--primary); font-size: 13px; font-weight: 700; }
  .user-name { font-size: 13px; font-weight: 600; color: var(--text-primary); max-width: 12ch; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .app-body { min-width: 0; padding: clamp(18px, 2.4vw, 36px); overflow: auto; background: var(--bg-page); }
  .side-nav, .app-body { scrollbar-width: thin; }
  /* 宽屏把账本导航与页面纸边排齐；选中时不挪动图标或文字。 */
  @media (min-width: 1024px) and (hover: hover) and (pointer: fine) {
    .app-bar {
      padding-inline: clamp(var(--spacing-6), 2.4vw, var(--spacing-10));
    }

    .app-body {
      padding-block: clamp(var(--spacing-4), 2.35vh, var(--spacing-6)) var(--spacing-8);
    }

    .side:not(.collapsed) .si {
      position: relative;
      padding-inline-start: var(--spacing-5);
    }

    .side:not(.collapsed) .si.active::before {
      position: absolute;
      inset-inline-start: var(--spacing-2);
      inline-size: 3px;
      block-size: var(--spacing-3);
      border: 0;
      border-radius: var(--radius-full);
      background: var(--sidebar-focus);
    }
  }
  /* 放大时让页面说明先收，让完整的今天日期和工具留在顶栏。 */
  @media (min-width: 761px) and (max-width: 1023px) and (hover: hover) and (pointer: fine) {
    .app-bar-left { flex: 1 1 auto; }
    .app-bar-right, .app-bar-date { flex: none; }
    .app-bar-date-label { display: inline; margin-inline-end: var(--spacing-1); }
  }
  @media (min-width: 761px) and (max-width: 860px) and (hover: hover) and (pointer: fine) {
    .app-bar, .app-bar-right { gap: var(--spacing-2); }
    .app-bar-desc { display: none; }
    .user-name { max-inline-size: 7ch; }
  }
  @media (prefers-reduced-motion: reduce) { .side { transition: none; } }
}
</style>
