<template>
  <div class="fixed-assets-tab">
    <AccountingTip page="assets" />
    <div class="row" style="margin-bottom:12px;">
      <div class="c4"><div class="stat-mini"><span class="stat-mini-label">资产原值</span><span class="stat-mini-value" style="color:var(--primary);">{{ moneyText(totalOriginal) }}</span></div></div>
      <div class="c4"><div class="stat-mini"><span class="stat-mini-label">累计折旧</span><span class="stat-mini-value" style="color:var(--warning);">{{ moneyText(totalDepreciation) }}</span></div></div>
      <div class="c4"><div class="stat-mini"><span class="stat-mini-label">资产净值</span><span class="stat-mini-value" style="color:var(--success);">{{ moneyText(totalNet) }}</span></div></div>
    </div>
    <el-card shadow="never">
      <template #header>
        <div class="card-header">
          <span class="page-title">固定资产管理</span>
          <div>
            <span style="font-size:12px;color:var(--text-placeholder);margin-right:8px;">折旧期间</span>
            <el-date-picker v-model="depreciatePeriod" type="month" value-format="YYYY-MM" style="width:140px;" />
            <el-button size="small" @click="handleBatchDepreciate" :loading="depreciating">计提折旧</el-button>
            <el-button type="primary" @click="showCreate()"><el-icon><Plus /></el-icon> 新增资产</el-button>
          </div>
        </div>
      </template>
      <FilterBar hint="找某项资产先用状态筛选。表头计提折旧按所选月份，行内操作只针对该资产。" @search="loadData" @reset="resetFilters">
        <el-select v-model="statusFilter" placeholder="状态筛选" clearable style="width:120px" @change="loadData">
          <el-option v-for="status in enumsStore.getValues('asset_status')" :key="status" :label="status" :value="status" />
        </el-select>
      </FilterBar>
      <el-table :data="list" stripe style="width:100%" v-loading="loading" :row-class-name="assetRowClass">
        <template #empty>
          <!-- 读取失败不得显示「暂无固定资产」 -->
          <el-empty v-if="listResource.status.value === 'error'" data-testid="fixed-assets-error"
                    description="固定资产列表读取失败，不能当作没有资产">
            <el-button size="small" @click="loadData">重新加载</el-button>
          </el-empty>
          <el-empty v-else-if="listResource.status.value === 'loading'" description="取数中…" />
          <el-empty v-else description="暂无固定资产" />
        </template>
        <el-table-column prop="asset_code" label="资产编码" min-width="130" />
        <el-table-column prop="name" label="资产名称" min-width="120" />
        <el-table-column prop="category" label="类别" min-width="100" align="center">
          <template #default="{ row }">            <span class="status-badge" v-if="row.category">{{ row.category }}</span><span v-else>-</span></template>
        </el-table-column>
        <el-table-column prop="original_value" label="原值" min-width="120" align="right"><template #default="{ row }"><span class="money">¥{{ formatMoney(row.original_value) }}</span></template></el-table-column>
        <el-table-column prop="salvage_rate" label="残值率" min-width="80" align="center"><template #default="{ row }">{{ (Number(row.salvage_rate) * 100).toFixed(0) }}%</template></el-table-column>
        <el-table-column prop="useful_life" label="使用寿命(月)" min-width="110" align="center" />
        <el-table-column prop="depreciation_method" label="折旧方法" min-width="110" align="center" />
        <el-table-column prop="start_date" label="开始日期" min-width="110" />
        <el-table-column prop="accumulated_depreciation" label="累计折旧" min-width="120" align="right"><template #default="{ row }"><span class="money">¥{{ formatMoney(row.accumulated_depreciation) }}</span></template></el-table-column>
        <el-table-column label="净值" min-width="120" align="right"><template #default="{ row }"><span class="money">¥{{ formatMoney(Number(row.original_value) - Number(row.accumulated_depreciation)) }}</span></template></el-table-column>
        <el-table-column prop="status" label="状态" min-width="80" align="center"><template #default="{ row }"><span class="status-badge" :class="statusType(row.status)">{{ row.status }}</span></template></el-table-column>
        <el-table-column label="操作" width="260" fixed="right">
          <template #default="{ row }">
            <el-button v-if="isActiveAsset(row)" size="small" link type="primary" @click="showEdit(row)">编辑</el-button>
            <el-button v-if="row.status==='在用'" size="small" link type="success" @click="handleDepreciate(row)">计提折旧</el-button>
            <el-button v-if="isActiveAsset(row)" size="small" link type="warning" @click="showDispose(row)">处置</el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <el-dialog v-model="dialogVisible" :title="isEdit ? '编辑固定资产' : '新增固定资产'" :width="desktopVisuals ? 'min(850px, calc(100vw - 48px))' : '680px'" destroy-on-close>
      <FlowGuidance data-testid="fixed-asset-next" :title="isEdit ? '更正资产资料' : '确认入账前核对原值与折旧起点'" check>
        {{ isEdit ? '可修改资产档案与后续折旧参数。原值和开始折旧日已锁定。已发生处置请回到资产列表选择处置。'
          : '使用寿命以月计；公司方式先登记应付，不直接扣银行款。实际个人垫付请填写真实垫付人。' }}
      </FlowGuidance>
      <el-form :model="form" label-width="0" class="asset-entry-form">
        <div class="fa-group" style="border-left-color:var(--primary);">
          <div class="fa-group-header">
            <span class="fa-group-tag" style="background:var(--primary-light);color:var(--primary);">基本信息</span>
          </div>
          <div class="fa-group-body">
            <div class="fa-field"><span class="fa-label" style="min-width:80px;">资产编码</span><el-input v-model="form.asset_code" placeholder="如 FA-001" /></div>
            <div class="fa-field"><span class="fa-label" style="min-width:80px;">资产名称</span><el-input v-model="form.name" placeholder="如 办公电脑" /></div>
            <div class="fa-field"><span class="fa-label" style="min-width:80px;">资产类别</span><el-select v-model="form.category" placeholder="选择资产类别" clearable style="width:100%;"><el-option v-for="opt in enumsStore.assetCategoryOptions" :key="opt.value" :label="opt.label" :value="opt.value" /></el-select></div>
          </div>
        </div>
        <div class="fa-group" style="border-left-color:var(--warning);">
          <div class="fa-group-header">
            <span class="fa-group-tag" style="background:var(--warning-light);color:var(--warning);">财务参数</span>
          </div>
          <div class="fa-group-body">
            <div class="fa-field"><span class="fa-label" style="min-width:100px;">原值</span><el-input v-if="isEdit" :model-value="form.original_value" disabled /><el-input-number v-else v-model="form.original_value" :min="0" :precision="2" style="width:100%" controls-position="right" /></div>
            <div class="fa-field"><span class="fa-label" style="min-width:100px;">残值率</span><el-input-number v-model="form.salvage_rate" :min="0" :max="1" :precision="2" :step="0.01" style="width:100%" controls-position="right" /></div>
            <div class="fa-field"><span class="fa-label" style="min-width:100px;">使用寿命（月）</span><el-input-number v-model="form.useful_life" aria-label="使用寿命（月）" :min="1" style="width:100%" controls-position="right" /></div>
            <div class="fa-field"><span class="fa-label" style="min-width:100px;">折旧方法</span><el-select v-model="form.depreciation_method" style="width:100%"><el-option label="年限平均法" value="年限平均法" /></el-select></div>
            <div v-if="!isEdit" class="fa-field"><span class="fa-label" style="min-width:100px;">增值税率</span><el-input-number v-model="form.tax_rate" :min="0" :max="1" :precision="2" :step="0.01" style="width:100%" controls-position="right" /></div>
            <div v-if="!isEdit" class="fa-field"><span class="fa-label" style="min-width:100px;">付款方式</span><el-select v-model="form.payment_method" style="width:100%"><el-option label="登记公司应付（不扣银行款）" value="company" /><el-option label="个人垫付（贷 2241 其他应付）" value="private_advance" /></el-select></div>
            <div class="fa-field" v-if="!isEdit && form.payment_method === 'private_advance'"><span class="fa-label" style="min-width:100px;">实际垫付人</span><el-input v-model="form.advancer_name" placeholder="必须填写真实垫付人姓名" /></div>
          </div>
        </div>
        <div class="fa-group" style="border-left-color:var(--success);">
          <div class="fa-group-header">
            <span class="fa-group-tag" style="background:var(--success-light);color:var(--success);">时间状态</span>
          </div>
          <div class="fa-group-body">
            <div class="fa-field"><span class="fa-label" style="min-width:100px;">开始折旧日</span><el-input v-if="isEdit" :model-value="form.start_date" disabled /><el-date-picker v-else v-model="form.start_date" type="date" placeholder="选择日期" value-format="YYYY-MM-DD" style="width:100%" /></div>
            <div class="fa-field"><span class="fa-label" style="min-width:100px;">累计折旧</span><el-input v-if="isEdit" :model-value="form.accumulated_depreciation" disabled /><el-input-number v-else v-model="form.accumulated_depreciation" :min="0" :precision="2" style="width:100%" controls-position="right" /></div>
            <div class="fa-field"><span class="fa-label" style="min-width:100px;">状态</span><el-input v-if="isEdit" :model-value="form.status" disabled /><el-select v-else v-model="form.status" style="width:100%"><el-option v-for="status in initialStatuses" :key="status" :label="status" :value="status" /></el-select></div>
          </div>
        </div>
      </el-form>
      <template #footer><el-button @click="dialogVisible = false">取消</el-button><el-button type="primary" @click="handleSave">{{ isEdit ? '保存' : '确认入账' }}</el-button></template>
    </el-dialog>

    <el-dialog v-model="disposeDialogVisible" title="处置固定资产" width="min(545px, calc(100vw - 28px))">
      <div v-if="disposingAsset">
        <section class="asset-dispose-review">
          <h3>这项资产已经报废或出售了吗？</h3>
          <dl>
            <div><dt>资产名称</dt><dd>{{ disposingAsset.name }}</dd></div>
            <div><dt>资产编码</dt><dd>{{ disposingAsset.asset_code }}</dd></div>
          </dl>
        </section>
        <el-form label-width="0">
          <div class="fg" style="border-left-color:var(--warning);">
            <div class="fgh"><span class="fgt" style="background:var(--warning-light);color:var(--warning);">处置信息</span></div>
            <div class="fgb">
              <div class="ff"><span class="fl" style="min-width:80px;">处置日期</span><el-date-picker v-model="disposeForm.disposal_date" type="date" value-format="YYYY-MM-DD" style="width:100%;" /></div>
              <div class="ff"><span class="fl" style="min-width:80px;">实际到账金额</span><el-input-number v-model="disposeForm.disposal_price" :min="0" :precision="2" style="width:100%;" controls-position="right" /></div>
              <template v-if="Number(disposeForm.disposal_price)>0">
                <div class="ff"><span class="fl">实际到账银行</span>
                  <el-select v-model="disposeForm.bank_account_id" :loading="disposeBanksLoading" placeholder="明确选择本次实际到账银行" :disabled="disposingBusy || !disposeBanksVerified" style="width:100%">
                    <el-option v-for="bank in disposeBanks" :key="bank.id" :value="bank.id" :label="bank.bank_name+'（尾号 '+String(bank.account_number||'').slice(-4)+'）'"/>
                  </el-select>
                </div>
                <el-alert v-if="!disposeBanksVerified&&!disposeBanksLoading" title="无法核实本账套银行账户，暂不能提交正价处置。" type="warning" :closable="false"/>
                <el-alert v-if="disposeBanksVerified&&!disposeBanks.length" title="没有可用的本账套银行账户，先核实实际到账，不得虚构银行。" type="warning" :closable="false"/>
                <el-checkbox v-model="disposeForm.received_confirmed" :disabled="disposingBusy">确认已实际到账，且本次到账尚未登记或导入为银行流水</el-checkbox>
                <p>尚未到账、或已导入待认领的款项不得通过这里再过账；请先核对原单及实际回款。</p>
              </template>
            </div>
          </div>
        </el-form>
      </div>
      <template #footer>
        <div class="asset-dispose-effect">
          <p><strong>确认处置：</strong>更新资产状态并生成处置凭证。</p>
          <p>请核对实际处置日期和价格。没有发生，请取消。</p>
          <p>零价报废不生成银行收款；正价处置仅处理尚未登记的真实到账，不适用预计售价或待收款。不能借通用凭证冲红代替原资产操作。</p>
        </div>
        <el-button :disabled="disposingBusy" @click="disposeDialogVisible=false">取消</el-button>
        <el-button type="warning" :disabled="!disposeReady" :loading="disposingBusy" @click="confirmDispose">确认处置</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import FlowGuidance from './FlowGuidance.vue'
import { ref, computed, watch, onUnmounted } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage } from 'element-plus'
import { Plus } from '@element-plus/icons-vue'
import fixedAssetsApi from '../api/fixedAssets'
import bankAccountsApi from '../api/bankAccounts'
import bankTransactionsApi from '../api/bankTransactions'
import financeApi from '../api/finance'
import { formatMoney } from '../utils/format'
import AccountingTip from './AccountingTip.vue'
import FilterBar from './FilterBar.vue'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { useDesktopVisuals } from '../composables/useDesktopVisuals'
import { httpReadResource } from '../composables/readAdapters'
import { decodePage } from '../composables/readResource'
import { useEnumsStore } from '../stores/enums'
import { useAccountStore } from '../stores/account'
import { useAuthStore } from '../stores/auth'
import { handleError } from '../api/index'
import { today, currentMonth } from '../utils/date'

// 类别下拉的合法值来自 /api/enums（真相源 backend/enums.py），界面不抄清单（G-33）
const enumsStore = useEnumsStore()
const accountStore = useAccountStore()
const desktopVisuals = useDesktopVisuals()

// 待办直达：/fixed-assets?asset=<id>&period=<YYYY-MM>。period 预选折旧期间，
// asset 由前端在列表里定位高亮；定位失败显式警告，不静默。
const route = useRoute()
const PERIOD_PATTERN = /^\d{4}-\d{2}$/
const routePeriod = typeof route.query.period === 'string' && PERIOD_PATTERN.test(route.query.period)
  ? route.query.period : ''

const statusFilter = ref('')
const dialogVisible = ref(false)
const isEdit = ref(false)
const editingId = ref(null)
const depreciatePeriod = ref(routePeriod || currentMonth())
const depreciating = ref(false)
const disposeDialogVisible = ref(false)
const disposingAsset = ref(null)
const disposeForm = ref({ disposal_price: null, disposal_date: '',bank_account_id:null,received_confirmed:false })
const disposeBanks=ref([]),disposeBanksVerified=ref(false),disposeBanksLoading=ref(false),disposingBusy=ref(false)
const disposeAuth=useAuthStore()
let disposeAlive=true,disposeScope=null
onUnmounted(()=>{disposeAlive=false})
const disposeKey=()=>JSON.stringify([accountStore.currentAccountId,accountStore.currentLedgerUid,accountStore.currentLedgerRevision,accountStore.currentLedgerGrant,
  accountStore.selectionRevision,accountStore.instanceId,disposeAuth.sessionRevision])
const sameDispose=scope=>disposeAlive&&scope===disposeScope&&scope?.key===disposeKey()
const disposeReady=computed(()=>{
  const f=disposeForm.value, p=Number(f.disposal_price)
  return disposeDialogVisible.value&&sameDispose(disposeScope)&&accountStore.currentLedgerWritable&&disposingAsset.value&&Boolean(f.disposal_date)
    &&f.disposal_price!==null&&f.disposal_price!==''&&Number.isFinite(p)&&p>=0&&!disposingBusy.value
    &&(p===0||(disposeBanksVerified.value&&disposeBanks.value.some(row=>row.id===f.bank_account_id)&&f.received_confirmed))
})
watch(()=>[disposeForm.value.disposal_price,disposeForm.value.bank_account_id,disposeForm.value.disposal_date],()=>{disposeForm.value.received_confirmed=false})
watch(disposeKey,()=>{disposeDialogVisible.value=false;disposeBanks.value=[];disposeBanksVerified.value=false})


// 固定资产列表：读取走取数资源，失败与空严格分开
const listParams = () => (statusFilter.value ? { status: statusFilter.value } : {})
const listResource = httpReadResource({
  request: () => fixedAssetsApi.getFixedAssets(listParams()),
  decode: (raw) => decodePage(raw, { label: '固定资产列表' }),
  isEmpty: (pageData) => pageData.items.length === 0,
  key: () => `${accountStore.currentAccountId}|${JSON.stringify(listParams())}`,
  label: '固定资产列表',
})
const list = computed(() => (listResource.status.value === 'success' ? listResource.data.value.items : []))
const loading = computed(() => listResource.status.value === 'loading')
const summary = computed(() => (listResource.status.value === 'success' ? listResource.data.value.raw.summary ?? null : null))

const defaultForm = () => ({
  asset_code: '', name: '', category: '', original_value: 0,
  salvage_rate: 0.05, useful_life: 12, depreciation_method: '年限平均法',
  start_date: today(),
  accumulated_depreciation: 0, status: '在用',
  // tax_rate / payment_method / advancer_name 自 T4 起必填（or 条件必填），无声明层默认：
  // 税率 0 = 不价税分离；付款方式决定贷方是 2202 应付还是 2241 其他应付款。
  tax_rate: 0, payment_method: 'company', advancer_name: ''
})
const form = ref(defaultForm())

// #180：原值/累计折旧合计读后端 /api/fixed-assets 的 summary（整个筛选集聚合），
// 前端不得对 list（当前页，默认 20 条）reduce
const totalOriginal = computed(() => {
  const raw = summary.value && summary.value.original_value_total
  return raw === null || raw === undefined ? null : Number(raw)
})
const totalDepreciation = computed(() => {
  const raw = summary.value && summary.value.accumulated_depreciation_total
  return raw === null || raw === undefined ? null : Number(raw)
})
const totalNet = computed(() => {
  if (totalOriginal.value === null || totalDepreciation.value === null) return null
  return totalOriginal.value - totalDepreciation.value
})

function moneyText(value) {
  if (value === null || value === undefined || Number.isNaN(value)) return '—'
  return `¥${formatMoney(value)}`
}

async function loadData() {
  await listResource.reload()
  if (listResource.status.value === 'error') {
    handleError(listResource.error.value, { defaultMsg: '加载固定资产列表失败，请检查网络连接' })
  }
}

function resetFilters() {
  statusFilter.value = ''
  loadData()
}

// 已在本页时再点待办，query 变化也要跟随预选折旧期间
watch(() => route.query.period, (value) => {
  if (typeof value === 'string' && PERIOD_PATTERN.test(value)) depreciatePeriod.value = value
})

const highlightAssetId = ref(null)
let locatedAssetId = null
// 触发时机：列表每次加载完都尝试；定位按参数值只消费一次——
// 翻页/重查不重复警告，重新带参进入才重试
watch([list, () => route.query.asset], () => {
  const id = Number(route.query.asset)
  if (!Number.isInteger(id) || id <= 0 || id === locatedAssetId) return
  locatedAssetId = id
  const row = list.value.find(item => item.id === id)
  if (!row) {
    ElMessage.warning(`待定位的资产 #${id} 不在当前列表，可能已处置、已删除或不在当前页；请核对状态筛选后查找。`)
    return
  }
  highlightAssetId.value = id
})

function assetRowClass({ row }) {
  return highlightAssetId.value !== null && row.id === highlightAssetId.value ? 'row-focus' : ''
}

function showCreate() {
  isEdit.value = false
  editingId.value = null
  form.value = defaultForm()
  dialogVisible.value = true
}

const initialStatuses = computed(() => enumsStore.getValues('active_asset_status'))

function isActiveAsset(row) {
  return row.can_edit === true
}

function showEdit(row) {
  if (!isActiveAsset(row)) return
  isEdit.value = true
  editingId.value = row.id
  form.value = { ...row }
  dialogVisible.value = true
}

async function handleSave() {
  try {
    if (isEdit.value) {
      const { asset_code, name, category, salvage_rate, useful_life, depreciation_method } = form.value
      await fixedAssetsApi.updateFixedAsset(editingId.value, {
        asset_code, name, category, salvage_rate, useful_life, depreciation_method,
      })
      ElMessage.success('更新成功')
    } else {
      const isAdvance = form.value.payment_method === 'private_advance'
      if (isAdvance && !String(form.value.advancer_name || '').trim()) {
        ElMessage.warning('个人垫付须填写实际垫付人')
        return
      }
      await fixedAssetsApi.createFixedAsset({
        ...form.value,
        advancer_name: isAdvance ? String(form.value.advancer_name).trim() : null,
      })
      ElMessage.success('创建成功')
    }
    dialogVisible.value = false
    loadData()
  } catch (e) {
    handleError(e, { defaultMsg: '保存固定资产失败，请检查输入数据是否正确' })
  }
}

async function showDispose(row){
  if(!accountStore.currentLedgerWritable)return
  const scope={key:disposeKey(),binding:{_boundAccountId:accountStore.currentAccountId,_boundLedgerUid:accountStore.currentLedgerUid,
    _boundLedgerRevision:accountStore.currentLedgerRevision,_boundLedgerGrant:accountStore.currentLedgerGrant,_boundInstanceId:accountStore.instanceId,_boundAuthSession:disposeAuth.sessionRevision}}
  disposeScope=scope;disposingAsset.value={...row}
  disposeForm.value={disposal_price:null,disposal_date:'',bank_account_id:null,received_confirmed:false}
  disposeDialogVisible.value=true;disposeBanks.value=[];disposeBanksVerified.value=false;disposeBanksLoading.value=true
  try{
    const raw=await bankAccountsApi.getBankAccounts(scope.binding)
    if(!sameDispose(scope))return
    const page=decodePage(raw,{label:'处置到账银行'})
    if(!Number.isInteger(page.total)||page.items.length!==page.total||
      new Set(page.items.map(bank=>bank?.id)).size!==page.items.length||
      !page.items.every(bank=>bank&&Number.isInteger(bank.id)&&bank.id>0&&
        Number.isInteger(bank.account_id)&&String(bank.account_id)===String(scope.binding._boundAccountId)&&
        typeof bank.bank_name==='string'&&bank.bank_name.trim()&&
        typeof bank.account_number==='string'&&bank.account_number.trim()))throw new Error('银行账户列表未完整核实')
    disposeBanks.value=page.items;disposeBanksVerified.value=true
  }catch{/* 正价因缺少真实银行停在待核，零价报废不依赖银行 */}
  finally{if(sameDispose(scope))disposeBanksLoading.value=false}
}

async function readPages(scope,read){
  const seen=new Set(),rows=[]
  let total=null
  for(let page=1;page<=100;page++){
    if(!sameDispose(scope))throw new Error('账本已切换')
    const actual=decodePage(await read({page,page_size:1000}),{label:'处置原单读回'})
    if(!sameDispose(scope)||!Number.isInteger(actual.total)||actual.total<0||(total!==null&&total!==actual.total))throw new Error('读回过程发生变化')
    total=actual.total
    for(const row of actual.items){
      if(!row||!Number.isInteger(row.id)||row.id<=0||seen.has(row.id)||
        !Number.isInteger(row.account_id)||String(row.account_id)!==String(scope.binding._boundAccountId))throw new Error('列表来源不稳定')
      seen.add(row.id);rows.push(row)
    }
    if(rows.length===total)return rows
    if(!actual.items.length||rows.length>total)break
  }
  throw new Error('未完整读回原单')
}
async function confirmDispose(){
  const scope=disposeScope
  if(!disposeReady.value||!sameDispose(scope))return
  const form={...disposeForm.value},id=disposingAsset.value.id,amount=Number(form.disposal_price)
  disposingBusy.value=true
  try{
    const receipt=await fixedAssetsApi.disposeFixedAsset(id,amount,form.disposal_date,amount>0?form.bank_account_id:null,scope.binding)
    if(!sameDispose(scope))return
    disposeDialogVisible.value=false
    const assets=await readPages(scope,params=>fixedAssetsApi.getFixedAssets({...params,status:'报废'},scope.binding))
    const asset=assets.find(row=>row.id===id&&row.status==='报废')
    let valid=Boolean(asset)&&receipt?.asset_id===id&&Number.isInteger(receipt?.voucher_id)&&receipt.voucher_id>0
      &&(amount===0?receipt.bank_transaction_id===null:Number.isInteger(receipt.bank_transaction_id)&&receipt.bank_transaction_id>0)
    // The product receipt supplies the exact original voucher and bank row. No old
    // message-only response, date or amount can be substituted for these identities.
    if(valid){
      const voucher=await financeApi.getJournalMove(receipt.voucher_id,scope.binding)
      if(!sameDispose(scope))return
      valid=voucher?.id===receipt.voucher_id&&voucher.source_model==='fixed_asset_disposal'&&voucher.source_id===id
        &&voucher.state==='posted'&&voucher.is_reversal===false&&typeof voucher.date==='string'&&voucher.date.slice(0,10)===form.disposal_date
    }
    if(amount>0){
      const rows=await readPages(scope,params=>bankTransactionsApi.getBankTransactions(form.bank_account_id,params,scope.binding))
      const matches=rows.filter(row=>String(row.account_id)===String(scope.binding._boundAccountId)&&row.related_entity_type==='fixed_asset_disposal'
        &&row.related_entity_id===id&&row.bank_account_id===form.bank_account_id&&row.transaction_type==='inflow'
        &&row.is_reversed===false)
      const match=matches[0],authority=match?.source_authority,refs=authority?.source_refs
      const actualAmount=match?.amount
      valid=valid&&matches.length===1&&match.id===receipt.bank_transaction_id&&authority?.status==='linked_document'
        &&authority.voucher_id===receipt.voucher_id&&Array.isArray(refs)&&refs.length===1
        &&refs[0]?.entity_type==='fixed_asset_disposal'&&refs[0]?.entity_id===id
        &&(typeof actualAmount==='number'||(typeof actualAmount==='string'&&actualAmount.trim()!==''))
        &&Math.round(Number(actualAmount)*100)===Math.round(amount*100)
        &&typeof match.transaction_date==='string'&&match.transaction_date.slice(0,10)===form.disposal_date
    }
    if(!sameDispose(scope))return
    await loadData()
    if(!sameDispose(scope))return
    if(valid)ElMessage.success(amount>0?'已核实资产处置状态与本次银行流水':'已核实资产零价报废状态')
    else ElMessage.warning('处置提交已返回，实际资产/银行原单仍待核对，不要重复登记。')
  }catch(e){
    if(sameDispose(scope)){
      disposeDialogVisible.value=false
      handleError(e,{defaultMsg:'处置结果尚未核实，请重新读取资产、银行原单，勿重复登记'})
      await loadData()
    }
  }finally{if(disposeAlive)disposingBusy.value=false}
}

async function handleDepreciate(row) {
  try {
    const period = depreciatePeriod.value
    const res = await fixedAssetsApi.depreciateFixedAsset(row.id, period)
    ElMessage.success(res.message || '折旧计提成功')
    loadData()
  } catch (e) {
    handleError(e, { defaultMsg: '计提折旧失败' })
  }
}

async function handleBatchDepreciate() {
  if (!depreciatePeriod.value) { ElMessage.warning('请选择折旧期间'); return }
  depreciating.value = true
  try {
    const res = await fixedAssetsApi.batchDepreciateFixedAssets(depreciatePeriod.value)
    ElMessage.success(`批量折旧完成: ${res.count}项资产已计提`)
    loadData()
  } catch (e) {
    handleError(e, { defaultMsg: '批量计提折旧失败' })
  } finally {
    depreciating.value = false
  }
}

function statusType(status) {
  const map = { '在用': 'success', '停用': 'warning', '报废': 'danger' }
  return map[status] || 'info'
}

useAccountAwareData(loadData)
enumsStore.fetchEnums()
</script>

<style scoped>
.fixed-assets-tab { padding: 0; }
:deep(tr.row-focus > td.el-table__cell) { background-color: var(--warning-light) !important; }
.row { display:flex; gap:12px; }
.c4 { flex:1; }
.stat-mini { background:var(--bg-card); border:1px solid var(--border-lighter); border-left:4px solid var(--primary); border-radius:12px; padding:14px 16px; }
.stat-mini-label { display:block; font-size:12px; color:var(--text-secondary); font-weight:500; margin-bottom:4px; }
.stat-mini-value { font-size:24px; font-weight:700; letter-spacing:-0.5px; }
.fa-group { background: var(--bg-elevated); border: 1px solid var(--border-lighter); border-left: 4px solid; border-radius: 12px; overflow: hidden; margin-bottom: 16px; }
.fa-group-header { padding: 12px 16px 4px; }
.fa-group-tag { display: inline-block; padding: 2px 12px; border-radius: 9999px; font-size: 12px; font-weight: 600; letter-spacing: 0.5px; }
.fa-group-body { padding: 4px 16px 12px; display: flex; flex-direction: column; gap: 10px; }
.fa-field { display: flex; align-items: center; gap: 12px; }
.fa-label { font-size: 13px; color: var(--text-regular); flex-shrink: 0; }
.asset-dispose-review { margin-block-end: var(--spacing-3); }
.asset-dispose-review h3 { font-size: 16px; line-height: 1.45; margin: 0 0 var(--spacing-2); }
.asset-dispose-review dl { margin: 0; }
.asset-dispose-review dl div { display: grid; grid-template-columns: 5.5em minmax(0, 1fr); gap: var(--spacing-2); padding-block: 4px; font-size: 14px; }
.asset-dispose-review dt { color: var(--text-secondary); }
.asset-dispose-review dd { margin: 0; font-weight: 600; overflow-wrap: anywhere; }
.asset-dispose-effect { text-align: start; margin-block-end: var(--spacing-2); color: var(--text-primary); }
.asset-dispose-effect p { margin: 0; font-size: 14px; line-height: 1.55; }
.asset-dispose-effect p + p { margin-top: 4px; }
.fg { background:var(--bg-elevated); border:1px solid var(--border-light); border-left:4px solid; border-radius:12px; overflow:hidden; }
.fgh { padding:12px 16px 4px; }
.fgt { display:inline-block; padding:2px 12px; border-radius:9999px; font-size:12px; font-weight:600; }
.fgb { padding:4px 16px 12px; display:flex; flex-direction:column; gap:10px; }
.ff { display:flex; align-items:center; gap:12px; }
.fl { font-size:13px; color:var(--text-regular); flex-shrink:0; }
@media (min-width: 1024px) and (hover: hover) and (pointer: fine) {
  .asset-entry-form .fa-group-body {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: var(--spacing-2) var(--spacing-4);
  }
  .asset-entry-form .fa-field { min-width: 0; }
  .asset-entry-form .fa-field > * { min-inline-size: 0; }
}
</style>
