<template>
  <div>
    <StatCards :items="[
      { label: '归集合计', value: formatMoney(totals.collected_total), color: 'primary' },
      { label: '已结转', value: formatMoney(totals.transferred_total), color: 'success' },
      { label: '未结转（在产品）', value: formatMoney(totals.unclosed_total), color: 'danger' }
    ]" />

    <el-card shadow="never">
      <template #header>
        <PageHeader title="项目成本台账" description="核金额进成本台账看来源；关联已有垫付与完工结转不是新增付款。">
          <template #actions>
            <el-button type="primary" @click="openCreateDialog">
              <el-icon><Plus /></el-icon> 新建项目
            </el-button>
          </template>
        </PageHeader>
      </template>

      <FilterBar hint="找在建项目用状态筛选。未结转金额及其来源要在项目行里逐笔核对。" @search="loadList" @reset="resetFilter">
        <el-select v-model="filterStatus" placeholder="项目状态" clearable style="width:160px;">
          <el-option v-for="opt in enumsStore.projectStatusOptions" :key="opt.value"
            :label="opt.label" :value="opt.value" />
        </el-select>
      </FilterBar>

      <el-table :data="projects" stripe style="width:100%" v-loading="loading">
        <template #empty>
          <!-- 读取失败不得显示「还没有项目」：失败与确实没有数据是两件事 -->
          <el-empty v-if="listResource.status.value === 'error'" data-testid="projects-error"
                    description="项目列表读取失败，不能当作没有项目">
            <el-button size="small" @click="loadList">重新加载</el-button>
          </el-empty>
          <el-empty v-else-if="listResource.status.value === 'loading'" description="取数中…" />
          <el-empty v-else description="还没有项目，点右上角「新建项目」先建一个项目主档" />
        </template>
        <el-table-column prop="name" label="项目名称" min-width="180" />
        <el-table-column label="状态" min-width="90" align="center">
          <template #default="{ row }">
            <el-tag :type="row.status === 'active' ? 'success' : 'info'" size="small">
              {{ enumsStore.getLabel('project_status', row.status) }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="归集合计" min-width="120" align="right">
          <template #default="{ row }"><span class="money">{{ formatMoney(row.collected_total) }}</span></template>
        </el-table-column>
        <el-table-column label="已结转" min-width="120" align="right">
          <template #default="{ row }"><span class="money">{{ formatMoney(row.transferred_amount) }}</span></template>
        </el-table-column>
        <el-table-column label="未结转" min-width="120" align="right">
          <template #default="{ row }">
            <span class="money" :style="{ color: row.unclosed_amount > 0 ? 'var(--danger)' : 'var(--text-secondary)' }">
              {{ formatMoney(row.unclosed_amount) }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="300" align="center" fixed="right">
          <template #default="{ row }">
            <ActionColumn :actions="[
              { key: 'ledger', label: '成本台账', type: 'info' },
              { key: 'hardware', label: '关联已有硬件垫付' },
              { key: 'transfer', label: '发起结转', disabled: row.unclosed_amount <= 0 }
            ]" @click="(key) => {
              if (key === 'ledger') openLedger(row)
              else if (key === 'hardware') openHardwareDialog(row)
              else if (key === 'transfer') openTransferDialog(row)
            }" />
          </template>
        </el-table-column>
      </el-table>
      <div class="table-note">
        未结转余额留在「生产成本」，完工结转后转入主营业务成本；月结不会自动结转项目成本。
        「关联已有硬件垫付」只把已由个人垫付过账的历史硬件支出挂到项目上，不新增付款、应付款或第二张生产成本凭证。
      </div>
    </el-card>

    <!-- 关联已有硬件垫付（#290）：无票、明细待核的历史硬件成本，只建立关联 -->
    <el-dialog v-model="hardwareDialogVisible" :title="`关联已有硬件垫付 - ${hardwareTarget?.name || ''}`"
      width="620px">
      <FlowGuidance title="先找到已过账的垫付单" check>
        建立项目归属，不重复新增付款或成本凭证。没有原始垫付单就先返回核实。
      </FlowGuidance>
      <el-alert v-if="hardwareCandidateState==='not_initialized'||hardwareCandidateState==='error'"
      :title="hardwareCandidateNote" type="warning" :closable="false" show-icon />
      <el-alert v-else-if="hardwareCandidateState==='loading'" title="正在核实已过账垫付单" type="info" :closable="false"/>
      <el-alert v-else-if="hardwareCandidateState==='ready' && collectableAdvances.length===0" title="已核实暂时没有符合归集条件的垫付单" type="info" :closable="false"/>
      <el-form :model="hardwareForm" :rules="hardwareRules" ref="hardwareFormRef" label-width="0">
        <FormGroup title="选择垫付单" color="warning">
          <FormField label="垫付单" label-width="90px" prop="personal_advance_id">
            <el-select v-model="hardwareForm.personal_advance_id" style="width:100%"
              placeholder="选择已由个人垫付、借方为生产成本的垫付单" :disabled="hardwareCandidateState!=='ready'" filterable>
              <el-option v-for="item in collectableAdvances" :key="item.id"
                :label="`${item.advance_no}｜${item.advancer_name}｜${formatMoney(item.amount)}`"
                :value="item.id" :disabled="!item.collectable" />
            </el-select>
          </FormField>
          <div class="info-line">
            <template v-if="hardwareSelected">
              已选垫付单金额：<b>{{ formatMoney(hardwareSelected.amount) }}</b>
              <span v-if="hardwareSelected.voucher_ref">
                ，凭证 #{{ hardwareSelected.voucher_ref }}（沿用该垫付单凭证，不再过账）
              </span>
            </template>
            <template v-else>尚未选择垫付单：金额与凭证都会取自选中的那张垫付单。</template>
          </div>
          <FormField label="记账日期" label-width="90px" prop="entry_date">
            <el-date-picker v-model="hardwareForm.entry_date" type="date"
              value-format="YYYY-MM-DD" style="width:100%;" />
          </FormField>
          <FormField label="待核说明" label-width="90px" prop="notes">
            <el-input v-model="hardwareForm.notes" type="textarea" :rows="3"
              placeholder="写明设备名称是暂称（「一批」只是金额汇总、不代表已核实台数）、日期是暂估、明细及票据待核" />
          </FormField>
        </FormGroup>
      </el-form>
      <div class="dialog-note">
        这条入口只用于<strong>无票、明细待核的历史硬件成本</strong>：金额与凭证都取自选中的垫付单，
        不生成付款、不生成应付款、不生成第二张生产成本凭证，公司银行余额不变。
        不借用「外包服务」或「人工」类别；供应商与发票在取得前不得虚构。
      </div>
      <template #footer>
        <el-button @click="hardwareDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="hardwareSubmitting" :disabled="hardwareCandidateState!=='ready'||!hardwareSelected?.collectable" @click="saveHardware">建立关联</el-button>
      </template>
    </el-dialog>

    <!-- 新建项目 -->
    <el-dialog v-model="createDialogVisible" title="新建项目" width="480px">
      <FlowGuidance data-testid="project-create-next" title="先建立项目主档">
        保存的是项目名称和状态，不等于归集成本或支付费用。
      </FlowGuidance>
      <el-form :model="createForm" :rules="createRules" ref="createFormRef" label-width="0">
        <FormGroup title="项目主档" color="primary">
          <FormField label="项目名称" label-width="90px" prop="name">
            <el-input v-model="createForm.name" placeholder="如：联通宽带设备安装项目" />
          </FormField>
          <FormField label="状态" label-width="90px">
            <el-select v-model="createForm.status" style="width:100%;">
              <el-option v-for="opt in enumsStore.projectStatusOptions" :key="opt.value"
                :label="opt.label" :value="opt.value" />
            </el-select>
          </FormField>
        </FormGroup>
      </el-form>
      <div class="dialog-note">同一本账里项目名称不能重复；重名会被拒绝，不会自动改名。</div>
      <template #footer>
        <el-button @click="createDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="createSubmitting" @click="saveCreate">保存</el-button>
      </template>
    </el-dialog>

    <!-- 发起完工结转 -->
    <el-dialog v-model="transferDialogVisible" :title="`完工结转 - ${transferTarget?.name || ''}`" width="520px">
      <FlowGuidance title="确认这次结转的范围和日期" check>
        这里结转该项目全部未结转成本。只处理某一笔，请回成本台账在对应明细行办。
      </FlowGuidance>
      <el-form :model="transferForm" :rules="transferRules" ref="transferFormRef" label-width="0">
        <FormGroup title="结转范围" color="success">
          <div class="info-line">未结转成本：<b>{{ formatMoney(transferTarget?.unclosed_amount) }}</b></div>
          <FormField label="结转日期" label-width="90px" prop="transfer_date">
            <el-date-picker v-model="transferForm.transfer_date" type="date"
              value-format="YYYY-MM-DD" style="width:100%;" />
          </FormField>
          <FormField label="备注" label-width="90px">
            <el-input v-model="transferForm.notes" type="textarea" :rows="2" placeholder="可选" />
          </FormField>
        </FormGroup>
      </el-form>
      <div class="dialog-note">
        一次结转该项目全部未结转归集行；只处理单笔请在成本台账对应归集行点「单独结转」。
      </div>
      <template #footer>
        <el-button @click="transferDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="transferSubmitting" @click="saveTransfer">确认结转</el-button>
      </template>
    </el-dialog>

    <!-- 成本台账抽屉 -->
    <el-drawer v-model="ledgerDrawerVisible" :title="`成本台账 - ${ledgerTarget?.name || ''}`" size="820px" direction="rtl">
      <div v-if="ledgerLoading">正在核实项目成本台账…</div>
      <div v-else-if="ledgerDrawerVisible && !ledgerReady">
        <el-alert title="成本台账未核实，请重新读取" type="warning" :closable="false" show-icon />
        <el-button size="small" @click="loadLedger(ledgerTarget?.id)">重新读取</el-button>
      </div>
      <div v-if="ledgerReady">
        <FlowGuidance title="先核对归集行来源，再决定是否结转">
          已经结转的行无需再操作；金额来源看本行单据和凭证列，不要重新登记付款。
        </FlowGuidance>
        <div class="drawer-summary">
          <span>归集合计 {{ formatMoney(ledgerTotals.collected_total) }}</span>
          <span>已结转 {{ formatMoney(ledgerTotals.transferred_total) }}</span>
          <span>未结转 {{ formatMoney(ledgerTotals.unclosed_amount) }}</span>
        </div>

        <h4 class="drawer-section">归集行明细</h4>
        <el-table :data="costEntries" stripe size="small">
          <template #empty><el-empty description="还没有归集成本" /></template>
          <el-table-column label="类型" min-width="100">
            <template #default="{ row }">
              {{ enumsStore.getLabel('project_cost_entry_type', row.entry_type) }}
              <el-tag v-if="row.pending_details" type="warning" size="small" class="pending-tag">
                {{ row.pending_details_label }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="金额" min-width="110" align="right">
            <template #default="{ row }"><span class="money">{{ formatMoney(row.amount) }}</span></template>
          </el-table-column>
          <el-table-column label="来源单据" min-width="180">
            <template #default="{ row }">{{ row.source_label || '-' }}</template>
          </el-table-column>
          <el-table-column label="凭证" min-width="190">
            <template #default="{ row }">{{ row.voucher_label }}</template>
          </el-table-column>
          <el-table-column label="业务日期" min-width="110">
            <template #default="{ row }">{{ row.voucher_date || '-' }}</template>
          </el-table-column>
          <el-table-column label="结转" min-width="90" align="center">
            <template #default="{ row }">
              <el-tag :type="row.transferred ? 'success' : 'warning'" size="small">
                {{ row.transferred ? '已结转' : '未结转' }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="110" align="center">
            <template #default="{ row }">
              <ActionColumn :actions="[
                { key: 'transferOne', label: '单独结转', type: 'success',
                  disabled: row.transferred || !ledgerActionsAllowed }
              ]" @click="() => openSingleTransfer(row)" />
            </template>
          </el-table-column>
          <el-table-column prop="notes" label="备注" min-width="140">
            <template #default="{ row }">{{ row.notes || '-' }}</template>
          </el-table-column>
        </el-table>
        <div class="table-note">
          <p>写「沿用…凭证」的归集行不再重复过账；「本行新建凭证」才表示另过一张。</p>
          <p>无票硬件标「明细及票据待核」时，名称与日期仍属暂估。「一批」只是金额汇总，不代表已核实台数。</p>
        </div>

        <h4 class="drawer-section">结转批次</h4>
        <el-table :data="transfers" stripe size="small">
          <template #empty><el-empty description="还没有结转批次" /></template>
          <el-table-column type="expand">
            <template #default="{ row }">
              <div class="batch-review" data-testid="project-transfer-detail">
                <p>批次 #{{ row.id }} · 已包含的归集明细，仅供查看</p>
              <el-table :data="row.entries" size="small" class="batch-detail">
                <el-table-column label="归集行" min-width="90">
                  <template #default="scope">#{{ scope.row.entry_id }}</template>
                </el-table-column>
                <el-table-column label="类型" min-width="100">
                  <template #default="scope">
                    {{ enumsStore.getLabel('project_cost_entry_type', scope.row.entry_type) }}
                  </template>
                </el-table-column>
                <el-table-column label="结转金额" min-width="110" align="right">
                  <template #default="scope"><span class="money">{{ formatMoney(scope.row.amount) }}</span></template>
                </el-table-column>
              </el-table>
              </div>
            </template>
          </el-table-column>
          <el-table-column label="批次" min-width="80">
            <template #default="{ row }">#{{ row.id }}</template>
          </el-table-column>
          <el-table-column label="结转日期" min-width="110">
            <template #default="{ row }">{{ row.transfer_date || '-' }}</template>
          </el-table-column>
          <el-table-column label="金额" min-width="110" align="right">
            <template #default="{ row }"><span class="money">{{ formatMoney(row.amount) }}</span></template>
          </el-table-column>
          <el-table-column label="行数" min-width="80" align="center">
            <template #default="{ row }">{{ row.entry_count }}</template>
          </el-table-column>
          <el-table-column label="状态" min-width="90" align="center">
            <template #default="{ row }">
              <el-tag :type="row.status === 'posted' ? 'success' : 'info'" size="small">
                {{ enumsStore.getLabel('project_cost_transfer_status', row.status) }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="100" align="center">
            <template #default="{ row }">
              <ActionColumn :actions="[
                { key: 'reverse', label: '红冲', type: 'danger',
                  confirm: '确定红冲这次结转？归集行会重新变为未结转，原凭证与明细保留。',
                  disabled: row.status !== 'posted' || !ledgerActionsAllowed }
              ]" @click="() => handleReverseTransfer(row)" />
            </template>
          </el-table-column>
        </el-table>

        <h4 class="drawer-section">生产成本期末余额拆分</h4>
        <el-table :data="balanceSplit" stripe size="small">
          <template #empty><el-empty description="暂无项目" /></template>
          <el-table-column prop="project_name" label="项目" min-width="160" />
          <el-table-column label="归集合计" min-width="110" align="right">
            <template #default="{ row }"><span class="money">{{ formatMoney(row.collected_total) }}</span></template>
          </el-table-column>
          <el-table-column label="已结转" min-width="110" align="right">
            <template #default="{ row }"><span class="money">{{ formatMoney(row.transferred_total) }}</span></template>
          </el-table-column>
          <el-table-column label="未结转" min-width="110" align="right">
            <template #default="{ row }"><span class="money">{{ formatMoney(row.unclosed_amount) }}</span></template>
          </el-table-column>
        </el-table>
        <div class="table-note">
          账面期末借方余额 {{ productionCostText }}，与上表未结转合计同口径（取自总账累计，不是本页加总）。
        </div>
      </div>
    </el-drawer>
  </div>
</template>

<script setup>
import FlowGuidance from '../components/FlowGuidance.vue'
import { computed, ref, shallowRef, watch, onUnmounted } from 'vue'
import { ElMessage } from 'element-plus'
import { Plus } from '@element-plus/icons-vue'
import StatCards from '../components/StatCards.vue'
import PageHeader from '../components/PageHeader.vue'
import FilterBar from '../components/FilterBar.vue'
import FormGroup from '../components/FormGroup.vue'
import FormField from '../components/FormField.vue'
import ActionColumn from '../components/ActionColumn.vue'
import projectsApi from '../api/projects'
import { formatMoney } from '../utils/format'
import { handleError } from '../utils/errorHandler'
import { today } from '../utils/date'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { httpReadResource } from '../composables/readAdapters'
import { decodePage, decodeFields, DecodeError } from '../composables/readResource'
import { createLedgerScope } from '../utils/ledgerScope'
import { useAccountStore } from '../stores/account'
import { useAuthStore } from '../stores/auth'
import { useEnumsStore } from '../stores/enums'

const enumsStore = useEnumsStore()
const accountStore = useAccountStore()

const filterStatus = ref('')
const totals = ref({ collected_total: 0, transferred_total: 0, unclosed_total: 0 })

// ── 项目列表：读取走取数资源，失败与空严格分开；合计取后端字段，本页不做金额加总 ──
const listParams = () => (filterStatus.value ? { status: filterStatus.value } : {})
const listResource = httpReadResource({
  request: () => projectsApi.getProjects(listParams()),
  decode: (raw) => decodePage(raw, { label: '项目列表' }),
  isEmpty: (pageData) => pageData.items.length === 0,
  key: () => `${accountStore.currentAccountId}|${JSON.stringify(listParams())}`,
  label: '项目列表',
})
const projects = computed(() => (listResource.status.value === 'success' ? listResource.data.value.items : []))
const loading = computed(() => listResource.status.value === 'loading')

const loadList = async () => {
  const current=await listResource.reload()
  if(!current&&listResource.status.value!=='error')return false
  if (listResource.status.value === 'error') {
    handleError(listResource.error.value, { defaultMsg: '获取项目列表失败' })
    totals.value = { collected_total: 0, transferred_total: 0, unclosed_total: 0 }
    return
  }
  totals.value = listResource.data.value.raw.totals || { collected_total: 0, transferred_total: 0, unclosed_total: 0 }
}

const resetFilter = () => { filterStatus.value = ''; loadList() }

// ── 新建项目 ──
const createDialogVisible = ref(false)
const createSubmitting = ref(false)
const createFormRef = ref(null)
const createForm = ref({ name: '', status: 'active' })
const createRules = {
  name: [{ required: true, message: '请填写项目名称', trigger: 'blur' }]
}

const openCreateDialog = () => {
  createForm.value = { name: '', status: 'active' }
  createFormRef.value?.clearValidate?.()
  createDialogVisible.value = true
}

const saveCreate = async () => {
  const valid = await createFormRef.value.validate().then(() => true).catch(() => false)
  if (!valid) return
  if (createSubmitting.value) return
  createSubmitting.value = true
  try {
    await projectsApi.createProject(createForm.value)
    ElMessage.success('项目已创建')
    createDialogVisible.value = false
    await loadList()
  } catch (e) {
    handleError(e, { defaultMsg: '创建项目失败' })
  } finally { createSubmitting.value = false }
}

// ── 关联已有硬件垫付（#290）：只建立关联，金额与凭证都取自垫付单 ──
const hardwareDialogVisible = ref(false)
const hardwareSubmitting = ref(false)
const hardwareFormRef = ref(null)
const hardwareTarget = ref(null)
const collectableAdvances = ref([])
const hardwareCandidateState=ref('loading'),hardwareCandidateNote=ref('')
const hardwareAuth=useAuthStore()
let hardwareReadId=0,alive=true
onUnmounted(()=>{alive=false;hardwareReadId++})
const hardwareKey=()=>JSON.stringify([accountStore.currentAccountId,accountStore.currentLedgerUid,
  accountStore.currentLedgerRevision,accountStore.currentLedgerGrant,accountStore.selectionRevision,accountStore.instanceId,hardwareAuth.sessionRevision])
const hardwareBinding=()=>({_boundAccountId:accountStore.currentAccountId,_boundLedgerUid:accountStore.currentLedgerUid,
  _boundLedgerRevision:accountStore.currentLedgerRevision,_boundLedgerGrant:accountStore.currentLedgerGrant,_boundInstanceId:accountStore.instanceId,_boundAuthSession:hardwareAuth.sessionRevision})
let hardwareScope=null
const sameHardware=scope=>alive&&scope===hardwareScope&&scope?.key===hardwareKey()&&hardwareDialogVisible.value

const hardwareForm = ref({ personal_advance_id: null, entry_date: '', notes: '' })
const hardwareRules = {
  personal_advance_id: [{ required: true, message: '请选择要关联的垫付单', trigger: 'change' }],
  entry_date: [{ required: true, message: '请选择记账日期', trigger: 'change' }],
  notes: [{ required: true, message: '请写明暂称口径、日期暂估与明细及票据待核', trigger: 'blur' }]
}

// 选中项按 id 对齐：下拉在部分环境里会把 value 回传成字符串，后端要的是整数 ID
const hardwareSelected = computed(() => {
  const id = Number(hardwareForm.value.personal_advance_id)
  return collectableAdvances.value.find(item => item.id === id) || null
})

// 默认说明：只填口径事实，不替用户断言设备台数或供应商（那是待核项）
const HARDWARE_DEFAULT_NOTES = '设备名称为暂称（「一批」是金额汇总，不代表已核实台数）；日期为暂估记账日；明细、型号、供应商及票据待核'

// A selectable advance must be the complete, distinct original returned by
// the scoped read. A malformed page is not an empty or verified candidate list.
const decodeCollectableAdvances=raw=>{
  const page=decodeFields(raw,{total:'number',items:'array',ledger_state:'string',note:'string'},
    {label:'硬件垫付候选'})
  requireLedgerFact(Number.isSafeInteger(page.total)&&page.total===page.items.length&&
    ['ready','not_initialized'].includes(page.ledger_state)&&
    (page.ledger_state!=='not_initialized'||page.total===0))
  const ids=new Set()
  for(const row of page.items){
    decodeFields(row,{id:'number',advancer_name:'string',amount:'number',description:'string',
      collectable:'boolean'},{label:'硬件垫付原单'})
    const optionalId=v=>v===null||positiveId(v)
    requireLedgerFact(positiveId(row.id)&&!ids.has(row.id)&&Number.isFinite(row.amount)&&row.amount>0&&
      (row.advance_no===null||typeof row.advance_no==='string')&&
      (row.advance_date===null||typeof row.advance_date==='string')&&
      optionalId(row.voucher_ref)&&optionalId(row.collected_entry_id)&&
      (!row.collectable||(positiveId(row.voucher_ref)&&row.collected_entry_id===null)))
    ids.add(row.id)
  }
  return page
}
const loadCollectableAdvances=async()=>{
  const run=++hardwareReadId,scope=hardwareScope
  hardwareCandidateState.value='loading';hardwareCandidateNote.value='';collectableAdvances.value=[]
  hardwareForm.value.personal_advance_id=null
  try{
    const collectable=decodeCollectableAdvances(await projectsApi.getCollectableAdvances(scope.binding))
    if(run!==hardwareReadId||!sameHardware(scope))return
    if(collectable?.ledger_state==='not_initialized'){
      hardwareCandidateState.value='not_initialized'
      hardwareCandidateNote.value=collectable.note||'总账尚未初始化，垫付候选待核；不能认定没有垫付。'
    }else if(collectable?.ledger_state==='ready'&&Array.isArray(collectable.items)){
      hardwareCandidateState.value='ready';collectableAdvances.value=collectable.items
    }else{
      hardwareCandidateState.value='error';hardwareCandidateNote.value='没有拿到已核实的总账候选，暂不能建立关联。'
    }
  }catch(e){
    if(run!==hardwareReadId||!sameHardware(scope))return
    hardwareCandidateState.value='error'
    hardwareCandidateNote.value='无法核实垫付候选，不能当作没有垫付。请重新打开并读取。'
    handleError(e,{defaultMsg:'获取可关联的垫付单失败'})
  }
}

const openHardwareDialog = async (row) => {
  hardwareTarget.value = row
  hardwareScope={key:hardwareKey(),binding:hardwareBinding()}
  hardwareForm.value = { personal_advance_id: null, entry_date: today(), notes: HARDWARE_DEFAULT_NOTES }
  hardwareFormRef.value?.clearValidate?.()
  hardwareDialogVisible.value = true
  await loadCollectableAdvances()
}

const saveHardware = async () => {
  const scope=hardwareScope
  if(!sameHardware(scope)||hardwareCandidateState.value!=='ready'||!hardwareSelected.value?.collectable)return
  if (!hardwareTarget.value) { ElMessage.warning('请先选择项目'); return }
  const valid = await hardwareFormRef.value.validate().then(() => true).catch(() => false)
  if (!valid||!sameHardware(scope)||!hardwareSelected.value?.collectable) return
  if (hardwareSubmitting.value) return
  hardwareSubmitting.value = true
  try {
    // 金额不传：取垫付单原额；凭证与金额都由后端从那张垫付单取，界面不另算一遍
    await projectsApi.createProjectCostEntry({
      project_id: hardwareTarget.value.id,
      entry_type: 'hardware_no_invoice',
      personal_advance_id: Number(hardwareForm.value.personal_advance_id),
      entry_date: hardwareForm.value.entry_date,
      withholding_tax_amount: '0.00',
      notes: hardwareForm.value.notes,
    },scope.binding)
    if(!sameHardware(scope))return
    ElMessage.success('已建立关联，未新增付款、应付款或第二张生产成本凭证')
    hardwareDialogVisible.value = false
    await loadList()
    if (ledgerDrawerVisible.value && ledgerTarget.value?.id === hardwareTarget.value.id) {
      await loadLedger(hardwareTarget.value.id)
    }
  } catch (e) {
    if(sameHardware(scope)){handleError(e, { defaultMsg: '建立关联失败，请核对原单' });await loadCollectableAdvances()}
  } finally { hardwareSubmitting.value = false }
}

// ── 单行结转：按勾选只结这一行（无票硬件常用）──
const openSingleTransfer = async (entry) => {
  if (!ledgerActionsAllowed.value || !costEntries.value.includes(entry) || entry.transferred) return
  const binding = ledgerBinding.value
  await performLedgerMutation(binding, 'posted', '已单独结转这一行', '单独结转失败', () =>
    projectsApi.transferProjectCost({
      project_id: binding.projectId,
      transfer_date: today(),
      entry_ids: [entry.id],
      expected_amount: entry.amount,
      notes: entry.pending_details ? '无票硬件单独结转（明细及票据待核，说明见归集行）' : '',
    }, binding.scope.api))
}

// ── 完工结转（整项目未结转一次结转）──
const transferDialogVisible = ref(false)
const transferSubmitting = ref(false)
const transferFormRef = ref(null)
const transferTarget = ref(null)
const transferForm = ref({ transfer_date: '', notes: '' })
const transferRules = {
  transfer_date: [{ required: true, message: '请选择结转日期', trigger: 'change' }]
}

const openTransferDialog = (row) => {
  transferTarget.value = row
  transferForm.value = { transfer_date: today(), notes: '' }
  transferFormRef.value?.clearValidate?.()
  transferDialogVisible.value = true
}

const saveTransfer = async () => {
  if (!transferTarget.value) { ElMessage.warning('请先选择项目'); return }
  const valid = await transferFormRef.value.validate().then(() => true).catch(() => false)
  if (!valid) return
  if (transferSubmitting.value) return
  transferSubmitting.value = true
  try {
    await projectsApi.transferProjectCost({
      project_id: transferTarget.value.id,
      transfer_date: transferForm.value.transfer_date,
      notes: transferForm.value.notes,
    })
    ElMessage.success('完工结转已入账')
    transferDialogVisible.value = false
    await loadList()
    if (ledgerDrawerVisible.value && ledgerTarget.value?.id === transferTarget.value.id) {
      await loadLedger(transferTarget.value.id)
    }
  } catch (e) {
    handleError(e, { defaultMsg: '结转失败' })
  } finally { transferSubmitting.value = false }
}

// ── 成本台账抽屉：归集行明细 + 结转批次 + 期末余额拆分 ──
const ledgerAuthority = createLedgerScope()
const ledgerDrawerVisible = ref(false)
const ledgerTarget = ref(null)
const ledgerBinding = shallowRef(null)
const ledgerMutation = shallowRef(null)
const ledgerCurrent = (binding) => alive && binding != null && ledgerBinding.value === binding &&
  ledgerDrawerVisible.value && ledgerTarget.value?.id === binding.projectId &&
  binding.scope.verified && ledgerAuthority.same(binding.scope)

const requireLedgerFact = (condition) => {
  if (!condition) throw new DecodeError('成本台账身份、金额或行状态不完整')
}
const positiveId = value => Number.isSafeInteger(value) && value > 0
const verifyTotals = (raw) => {
  const totals = decodeFields(raw, { collected_total: 'number', transferred_total: 'number',
    unclosed_amount: 'number' }, { label: '成本台账合计' })
  requireLedgerFact(Object.values(totals).every(Number.isFinite))
  return totals
}
const decodeProjectLedger = ([entries, batchLedger], projectId) => {
  const entryPage = decodePage(entries, { label: '项目归集明细' })
  const batchPage = decodePage(batchLedger, { label: '项目结转批次' })
  requireLedgerFact(entries.project_id === projectId && batchLedger.project_id === projectId &&
    entryPage.total === entryPage.items.length && batchPage.total === batchPage.items.length)
  const totals = verifyTotals(entries.totals)
  for (const row of entryPage.items) {
    decodeFields(row, { id: 'number', amount: 'number', transferred: 'boolean',
      pending_details: 'boolean' }, { label: '项目归集行' })
    requireLedgerFact(positiveId(row.id) && Number.isFinite(row.amount) && row.amount > 0)
  }
  for (const row of batchPage.items) {
    decodeFields(row, { id: 'number', amount: 'number', status: 'string', entry_count: 'number',
      entries: 'array' }, { label: '项目结转批次' })
    requireLedgerFact(positiveId(row.id) && Number.isFinite(row.amount) && row.amount > 0 &&
      enumsStore.getValues('project_cost_transfer_status').includes(row.status) && row.entry_count === row.entries.length)
    for (const detail of row.entries) {
      decodeFields(detail, { entry_id: 'number', amount: 'number' }, { label: '结转归集行' })
      requireLedgerFact(positiveId(detail.entry_id) && Number.isFinite(detail.amount))
    }
  }
  const { production_cost: production } = decodeFields(batchLedger.balance,
    { production_cost: 'object' }, { label: '期末余额' })
  const { by_project: byProject } = decodeFields(production, { by_project: 'array' }, { label: '余额拆分' })
  requireLedgerFact(production.closing_debit_balance === null ||
    Number.isFinite(production.closing_debit_balance))
  for (const row of byProject) {
    decodeFields(row, { project_id: 'number', project_name: 'string' }, { label: '项目余额拆分' })
    requireLedgerFact(positiveId(row.project_id))
    verifyTotals(row)
  }
  return { entries: entryPage.items, transfers: batchPage.items, totals, balanceSplit: byProject,
    productionCostBalance: production.closing_debit_balance }
}
const ledgerResource = httpReadResource({
  key: () => JSON.stringify([ledgerDrawerVisible.value, ledgerBinding.value?.projectId]),
  request: async apiScope => {
    const binding = ledgerBinding.value
    if (!ledgerCurrent(binding)) throw new DecodeError('当前项目台账待核')
    await enumsStore.fetchEnums()
    if (!ledgerCurrent(binding) || !enumsStore.getValues('project_cost_transfer_status').length)
      throw new DecodeError('项目结转状态范围尚未核实')
    return Promise.all([
      projectsApi.getProjectCostEntries(binding.projectId, undefined, apiScope),
      projectsApi.getProjectTransfers(binding.projectId, apiScope),
    ])
  },
  decode: raw => decodeProjectLedger(raw, ledgerBinding.value?.projectId),
  label: '项目成本台账',
})
const ledgerReady = computed(() =>
  ledgerCurrent(ledgerBinding.value) && ledgerResource.status.value === 'success')
const ledgerActionsAllowed = computed(() =>
  ledgerReady.value && ledgerBinding.value.scope.writable && !ledgerMutation.value)
const ledgerLoading = computed(() =>
  ledgerCurrent(ledgerBinding.value) && ledgerResource.status.value === 'loading')
const ledgerData = computed(() => ledgerReady.value ? ledgerResource.data.value : null)
const costEntries = computed(() => ledgerData.value?.entries || [])
const transfers = computed(() => ledgerData.value?.transfers || [])
const ledgerTotals = computed(() => ledgerData.value?.totals)
const balanceSplit = computed(() => ledgerData.value?.balanceSplit || [])
const productionCostBalance = computed(() => ledgerData.value?.productionCostBalance)

const invalidateLedger = () => {
  ledgerResource.invalidate()
  ledgerBinding.value = null
  ledgerTarget.value = null
  ledgerMutation.value = null
}
watch(ledgerDrawerVisible, visible => { if (!visible) invalidateLedger() }, { flush: 'sync' })
watch(ledgerAuthority.key, () => {
  ledgerDrawerVisible.value = false
  invalidateLedger()
}, { flush: 'sync' })

const loadLedger = async (projectId) => {
  const binding = ledgerBinding.value
  if (!ledgerCurrent(binding) || binding.projectId !== projectId) return false
  return ledgerResource.reload()
}

const openLedger = async (row) => {
  const scope = ledgerAuthority.capture()
  if (!scope.verified || !positiveId(row.id) || !projects.value.includes(row)) return
  invalidateLedger()
  ledgerTarget.value = row
  ledgerBinding.value = { projectId: row.id, scope }
  ledgerDrawerVisible.value = true
  await loadLedger(row.id)
}

const performLedgerMutation = async (binding, status, successText, failureText, submit, expectedId) => {
  const token = {}
  ledgerMutation.value = token
  const current = () => ledgerCurrent(binding) && ledgerMutation.value === token
  try {
    const result = await submit()
    if (!current()) return
    requireLedgerFact(result?.success === true && result.entity_type === 'project_transfer' &&
      positiveId(result.entity_id) && result.data?.project_id === binding.projectId &&
      result.data?.transfer_id === result.entity_id && result.data?.status === status &&
      (expectedId === undefined || result.entity_id === expectedId))
    ElMessage.success(successText)
  } catch (e) {
    if (current()) handleError(e, { defaultMsg: failureText })
  } finally {
    if (current()) {
      // 写入结果不明确也重新核读；不能继续使用提交前的可操作明细。
      try {
        await loadLedger(binding.projectId)
        if (current()) await loadList()
      } finally {
        if (current()) ledgerMutation.value = null
      }
    }
  }
}

const handleReverseTransfer = async (row) => {
  if (!ledgerActionsAllowed.value || !transfers.value.includes(row) || row.status !== 'posted') return
  const binding = ledgerBinding.value
  await performLedgerMutation(binding, 'reversed', '结转已红冲，归集行重新变为未结转', '红冲结转失败', () =>
    projectsApi.reverseProjectCostTransfer({
      transfer_id: row.id, expected_project_id: binding.projectId,
    }, binding.scope.api), row.id)
}

// 总账未初始化时后端不回数值，这里也不把"读不到"显示成 0.00
const productionCostText = computed(() =>
  productionCostBalance.value === null ? '读不到（总账未初始化）' : formatMoney(productionCostBalance.value))

enumsStore.fetchEnums()
useAccountAwareData(loadList)
</script>

<style scoped>
.money { font-variant-numeric: tabular-nums; }
.table-note { margin-top:10px; font-size:12px; color:var(--text-secondary); }
.dialog-note { margin-top:8px; font-size:12px; color:var(--text-secondary); }
.info-line { font-size:13px; color:var(--text-regular); margin-bottom:8px; }
.drawer-summary { display:flex; gap:18px; font-size:13px; color:var(--text-regular); margin-bottom:12px; }
.drawer-section { margin:16px 0 8px; font-size:14px; color:var(--text-primary); }
.batch-detail { margin:0 12px; }
.pending-tag { margin-left:6px; }
.batch-review { padding: var(--spacing-2) var(--spacing-3); }
.batch-review p { margin: 0 0 var(--spacing-2); color: var(--text-secondary); line-height: 1.5; }
.table-note p { margin-block: 4px; }
</style>
