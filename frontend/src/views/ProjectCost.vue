<template>
  <div>
    <StatCards :items="[
      { label: '归集合计', value: formatMoney(totals.collected_total), color: 'primary' },
      { label: '已结转', value: formatMoney(totals.transferred_total), color: 'success' },
      { label: '未结转（在产品）', value: formatMoney(totals.unclosed_total), color: 'danger' }
    ]" />

    <el-card shadow="never">
      <template #header>
        <PageHeader title="项目成本台账">
          <template #actions>
            <el-button type="primary" @click="openCreateDialog">
              <el-icon><Plus /></el-icon> 新建项目
            </el-button>
          </template>
        </PageHeader>
      </template>

      <FilterBar @search="loadList" @reset="resetFilter">
        <el-select v-model="filterStatus" placeholder="项目状态" clearable style="width:160px;">
          <el-option v-for="opt in enumsStore.projectStatusOptions" :key="opt.value"
            :label="opt.label" :value="opt.value" />
        </el-select>
      </FilterBar>

      <el-table :data="projects" stripe style="width:100%" v-loading="loading">
        <template #empty>
          <el-empty description="还没有项目，点右上角「新建项目」先建一个项目主档" />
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
        <el-table-column label="操作" width="220" align="center" fixed="right">
          <template #default="{ row }">
            <ActionColumn :actions="[
              { key: 'ledger', label: '成本台账', type: 'info' },
              { key: 'transfer', label: '发起结转', disabled: row.unclosed_amount <= 0 }
            ]" @click="(key) => {
              if (key === 'ledger') openLedger(row)
              else if (key === 'transfer') openTransferDialog(row)
            }" />
          </template>
        </el-table-column>
      </el-table>
      <div class="table-note">
        未结转余额留在「生产成本」，完工结转后转入主营业务成本；月结不会自动结转项目成本。
      </div>
    </el-card>

    <!-- 新建项目 -->
    <el-dialog v-model="createDialogVisible" title="新建项目" width="480px">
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
        一次结转该项目全部未结转归集行；只想结一部分请先在成本台账里勾选归集行。
      </div>
      <template #footer>
        <el-button @click="transferDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="transferSubmitting" @click="saveTransfer">确认结转</el-button>
      </template>
    </el-dialog>

    <!-- 成本台账抽屉 -->
    <el-drawer v-model="ledgerDrawerVisible" :title="`成本台账 - ${ledgerTarget?.name || ''}`" size="820px" direction="rtl">
      <div v-loading="ledgerLoading">
        <div class="drawer-summary">
          <span>归集合计 {{ formatMoney(ledgerTotals.collected_total) }}</span>
          <span>已结转 {{ formatMoney(ledgerTotals.transferred_total) }}</span>
          <span>未结转 {{ formatMoney(ledgerTotals.unclosed_amount) }}</span>
        </div>

        <h4 class="drawer-section">归集行明细</h4>
        <el-table :data="costEntries" stripe size="small">
          <template #empty><el-empty description="还没有归集成本" /></template>
          <el-table-column label="类型" min-width="100">
            <template #default="{ row }">{{ enumsStore.getLabel('project_cost_entry_type', row.entry_type) }}</template>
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
          <el-table-column prop="notes" label="备注" min-width="140">
            <template #default="{ row }">{{ row.notes || '-' }}</template>
          </el-table-column>
        </el-table>
        <div class="table-note">
          写「沿用…凭证」的归集行不再重复过账（成本凭证由那张单据自己承担）；写「本行新建凭证」的是这笔归集行另过的一张。
        </div>

        <h4 class="drawer-section">结转批次</h4>
        <el-table :data="transfers" stripe size="small">
          <template #empty><el-empty description="还没有结转批次" /></template>
          <el-table-column type="expand">
            <template #default="{ row }">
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
                  disabled: row.status !== 'posted' }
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
import { computed, ref } from 'vue'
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
import { useEnumsStore } from '../stores/enums'

const enumsStore = useEnumsStore()

const projects = ref([])
const loading = ref(false)
const filterStatus = ref('')
const totals = ref({ collected_total: 0, transferred_total: 0, unclosed_total: 0 })

// ── 项目列表（合计取后端字段，本页不做金额加总）──
const loadList = async () => {
  loading.value = true
  try {
    const params = filterStatus.value ? { status: filterStatus.value } : {}
    const data = await projectsApi.getProjects(params)
    projects.value = data?.items || []
    totals.value = data?.totals || { collected_total: 0, transferred_total: 0, unclosed_total: 0 }
  } catch (e) {
    handleError(e, { defaultMsg: '获取项目列表失败' })
    projects.value = []
  } finally { loading.value = false }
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
const ledgerDrawerVisible = ref(false)
const ledgerLoading = ref(false)
const ledgerTarget = ref(null)
const costEntries = ref([])
const transfers = ref([])
const ledgerTotals = ref({ collected_total: 0, transferred_total: 0, unclosed_amount: 0 })
const balanceSplit = ref([])
const productionCostBalance = ref(null)

const loadLedger = async (projectId) => {
  ledgerLoading.value = true
  try {
    const [entries, batchLedger] = await Promise.all([
      projectsApi.getProjectCostEntries(projectId),
      projectsApi.getProjectTransfers(projectId),
    ])
    costEntries.value = entries?.items || []
    ledgerTotals.value = entries?.totals || { collected_total: 0, transferred_total: 0, unclosed_amount: 0 }
    transfers.value = batchLedger?.items || []
    balanceSplit.value = batchLedger?.balance?.production_cost?.by_project || []
    productionCostBalance.value = batchLedger?.balance?.production_cost?.closing_debit_balance ?? null
  } catch (e) {
    handleError(e, { defaultMsg: '获取成本台账失败' })
    costEntries.value = []
    transfers.value = []
    balanceSplit.value = []
  } finally { ledgerLoading.value = false }
}

const openLedger = async (row) => {
  ledgerTarget.value = row
  ledgerDrawerVisible.value = true
  await loadLedger(row.id)
}

const handleReverseTransfer = async (row) => {
  try {
    await projectsApi.reverseProjectCostTransfer({ transfer_id: row.id })
    ElMessage.success('结转已红冲，归集行重新变为未结转')
    if (ledgerTarget.value) await loadLedger(ledgerTarget.value.id)
    await loadList()
  } catch (e) {
    handleError(e, { defaultMsg: '红冲结转失败' })
  }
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
</style>
