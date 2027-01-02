<template>
  <div class="report-versions" data-testid="report-versions">
    <div class="fg">
      <div class="fg-title">保存本次口径</div>
      <p class="report-versions-help">保存当前账本、所选期间及来源快照。保存版本不代表导出、报送或缴款；数据变化后旧版本保留并标记过期。</p>
      <p class="report-versions-help">上方模板导出使用当前查询结果；固定版本文件请在下方对应版本中导出。出现变化提示后，请先重新查询核对。</p>
      <FormField label="口径说明" label-width="90px">
        <el-input v-model="basisNote" type="textarea" :rows="2" maxlength="2000" show-word-limit
          aria-label="本次报表口径说明" placeholder="填写本次明确采用的核算依据；不要编造费用处理历史差异" />
      </FormField>
      <el-button type="primary" :disabled="!basisNote.trim() || !date || !fingerprint || loading" :loading="saving" @click="save">保存本地版本</el-button>
    </div>
    <p v-if="error" role="alert" class="report-versions-error">{{ error }}</p>
    <div class="report-versions-controls">
      <label for="report-version-selection">已保存版本</label>
      <el-select id="report-version-selection" v-model="selectedId" placeholder="请选择要核对的固定版本" :loading="loading" :disabled="saving" @change="onSelectChange">
        <el-option v-for="version in versions" :key="version.id" :value="version.id"
          :label="`版本${version.id} · ${version.period_start}至${version.period_end}${version.stale ? ' · 已过期' : ''}`" />
      </el-select>
      <el-button :disabled="saving" @click="load">刷新版本列表</el-button>
    </div>
    <el-empty v-if="!loading && !versions.length && !error" description="尚未保存报表版本" />
    <div v-if="detail" class="fg" data-testid="report-version-detail">
      <div class="fg-title">版本{{ detail.id }} · {{ detail.period_start }} 至 {{ detail.period_end }}</div>
      <p><strong>{{ detail.stale ? '已过期：当前账面或来源已变化，旧快照仍保留。' : '当前账面与保存快照一致。' }}</strong></p>
      <p>原口径：{{ detail.basis_note }}</p>
      <p v-if="detail.stale && !detail.differences.length" class="report-versions-help">金额相同，但报表来源或表头有变化，请核对后另存新版本。</p>
      <p v-if="statusSummary" data-testid="version-status-summary" class="report-versions-help">{{ statusSummary }}</p>
      <el-table v-if="detail.differences.length" :data="detail.differences" border size="small">
        <el-table-column prop="name" label="差异项目" min-width="130" />
        <el-table-column label="所属列" min-width="110"><template #default="{ row }">{{ columnLabel(row.column) }}</template></el-table-column>
        <el-table-column prop="saved_amount" label="原版本金额" min-width="110" align="right"><template #default="{ row }"><span class="money">{{ row.saved_amount ?? '待确认' }}</span></template></el-table-column>
        <el-table-column prop="current_amount" label="当前账面金额" min-width="110" align="right"><template #default="{ row }"><span class="money">{{ row.current_amount ?? '待确认' }}</span></template></el-table-column>
        <el-table-column prop="difference" label="当前减原版本" min-width="110" align="right"><template #default="{ row }"><span class="money">{{ row.difference ?? '待确认' }}</span></template></el-table-column>
      </el-table>
      <ReportEvidencePanel :key="detail.id" :version="detail" @changed="refreshDetail" />
    </div>
  </div>
</template>

<script setup>
import { ref, computed, watch, onBeforeUnmount } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage } from 'element-plus'
import FormField from './FormField.vue'
import ReportEvidencePanel from './ReportEvidencePanel.vue'
import { listReportVersions, getReportVersion, saveReportVersion } from '../api/reportVersions'
import { summarizeStatusChain } from '../utils/reportStatus'
import {createLedgerScope} from '../utils/ledgerScope'
import { decodeReportVersionDetail } from '../utils/reportVersionDetail'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { handleError } from '../utils/errorHandler'

const props = defineProps({ reportType: { type: String, required: true }, date: { type: String, required: true }, fingerprint: { type: String, required: true } })

// 待办直达：/financial-reports?tab=cwbb-xqykjzz&version=<id>。参数在组件建立时消费一次；
// 报表查询会改变 fingerprint 并触发版本列表重载，重载会清空选中与详情，所以 pending
// 版本在用户主动选择/保存之前于每次列表加载后重新应用，重放即自愈。
const route = useRoute()
const routeVersionId = Number(Array.isArray(route.query.version) ? route.query.version[0] : route.query.version)
const pendingVersionId = ref(Number.isInteger(routeVersionId) && routeVersionId > 0 ? routeVersionId : null)

const basisNote = ref('')
const versions = ref([])
const detail = ref(null)
const selectedId = ref(null)
const loading = ref(false)
const saving = ref(false)
const error = ref('')
const statusSummary = computed(() => summarizeStatusChain(detail.value?.status_chain || []))
let epoch=0, detailReadRevision=0
const authority=createLedgerScope()
watch(authority.key,()=>{invalidate();versions.value=[];basisNote.value=''},{flush:'sync'})
const columnLabel = column => ({ period_amount: '本期', cumulative_amount: '本年累计', prior_amount: '上年', end_amount: '期末', start_amount: '年初' })[column] || column
const sameVersion=(result,id,scope)=>Number.isInteger(id)&&id>0&&result?.id===id&&result.account_id===Number(scope.api._boundAccountId)
function invalidate() {
  epoch++
  detail.value = null
  selectedId.value = null
  error.value = ''
  loading.value = false
  saving.value = false
}
async function load() {
  invalidate()
  const version=epoch,scope=authority.capture()
  if(!scope.verified)return
  versions.value = []
  loading.value = true
  try {
    const result = await listReportVersions(scope.api)
    if (version === epoch) versions.value = result.items
  } catch (e) {
    if (version === epoch) error.value = handleError(e, { defaultMsg: '读取报表版本失败，请重试' }).message
  } finally { if (version === epoch) loading.value = false }
}

async function applyPendingVersion() {
  const id = pendingVersionId.value
  if (id === null) return
  const found = versions.value.some(item => item.id === id)
  if (!found) {
    ElMessage.warning(`待核对的报表版本 #${id} 不在版本列表中，可能已删除或属于其他账本；请从「已保存版本」手动选择。`)
    pendingVersionId.value = null
    return
  }
  selectedId.value = id
  await readSelected()
}

// 列表每次加载完都尝试应用待办版本；loading 守卫挡掉 load() 先置空数组再异步取数
// 的中间态（否则会误报"版本不存在"并清掉 pending）。不在 load() 内 await，避免
// readSelected 的竞态计数把 load 自己的 loading 复位守卫判失效
watch(versions, () => { if (!loading.value) applyPendingVersion() })

async function save() {
  const version=epoch,scope=authority.capture()
  if (!scope.verified||!scope.writable||saving.value || !basisNote.value.trim()) return
  saving.value = true
  ++detailReadRevision
  error.value = ''
  try {
    const result = await saveReportVersion({ report_type: props.reportType, date: props.date, basis_note: basisNote.value, expected_fingerprint: props.fingerprint },scope.api)
    if (version !== epoch) return
    pendingVersionId.value = null
    detail.value=null
    try{
      if(!Number.isInteger(result?.id)||result.id<=0||result.account_id!==Number(scope.api._boundAccountId))throw new Error('版本未核实')
      selectedId.value=result.id
      const revision=++detailReadRevision
      const actual=await getReportVersion(result.id,scope.api)
      if(version!==epoch||revision!==detailReadRevision||!authority.same(scope))return
      if(!sameVersion(actual,result.id,scope))throw new Error('版本未核实')
      const verified=decodeReportVersionDetail(actual)
      detail.value=verified
      versions.value=[verified,...versions.value]
      ElMessage.success('已读回保存的本地版本，尚未报送')
    }catch{if(version===epoch&&authority.same(scope))error.value='保存结果已返回，实际版本待核。请重新读取，不重复保存。'}
  } catch (e) {
    if (version === epoch) error.value = handleError(e, { defaultMsg: '保存报表版本失败' }).message
  } finally { if (version === epoch) saving.value = false }
}
async function readSelected() {
  const version=++epoch,scope=authority.capture()
  const id=selectedId.value
  if(!scope.verified)return
  const revision=++detailReadRevision
  detail.value = null
  error.value = ''
  try {
    const result = await getReportVersion(id,scope.api)
    if(version!==epoch || revision!==detailReadRevision || id!==selectedId.value || !authority.same(scope))return
    if(!sameVersion(result,id,scope))throw new Error('返回的固定版本或账本与选择不一致，请重新读取')
    detail.value = decodeReportVersionDetail(result)
  } catch (e) {
    if (version === epoch && revision===detailReadRevision && id===selectedId.value && authority.same(scope)) error.value = handleError(e, { defaultMsg: '读取固定版本失败' }).message
  }
}

// 用户手动切换版本：待办版本让位，之后不再重放
function onSelectChange() {
  pendingVersionId.value = null
  readSelected()
}
async function refreshDetail() {
  const version=epoch,scope=authority.capture()
  if(!scope.verified||saving.value)return
  const revision=++detailReadRevision
  const id = selectedId.value
  try {
    const result = await getReportVersion(id,scope.api)
    if(version!==epoch || revision!==detailReadRevision || id!==selectedId.value || !authority.same(scope))return
    if(!sameVersion(result,id,scope)){detail.value=null;throw new Error('返回的固定版本或账本与选择不一致，请重新读取')}
    detail.value = decodeReportVersionDetail(result)
  } catch (e) {
    if (version === epoch && revision===detailReadRevision && id===selectedId.value && authority.same(scope)) {detail.value=null;error.value = handleError(e, { defaultMsg: '资料已保存，刷新版本失败，请重新读取' }).message}
  }
}
watch(() => [props.reportType, props.date, props.fingerprint], load)
onBeforeUnmount(invalidate)
useAccountAwareData(() => { basisNote.value = ''; load() })
</script>

<style scoped>
.report-versions { margin: 16px 0; }
.report-versions-help { color: var(--text-regular); line-height: 1.6; }
.report-versions-controls { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin: 12px 0; }
.report-versions-controls :deep(.el-select) { width: min(100%, 440px); }
.report-versions-error { color: var(--danger); }
</style>
