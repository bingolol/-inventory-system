<template>
  <div>
    <AccountingTip page="surcharge" />
    <StatCards :items="[
      { label: '待申报期间', value: pendingCount, color: 'warning' },
      { label: '已登记申报事实', value: declaredCount, color: 'success' },
      { label: '全部期间', value: tableData.length, color: 'primary' }
    ]" />

    <el-alert v-if="legacyRows.length" title="旧申报原记录保留，属期或身份待核，不重新申报" type="warning" :closable="false">
      <div v-for="row in legacyRows" :key="row.period">
        {{ row.period }}（{{ row.period_start }} 至 {{ row.period_end }}）
        原建议 {{ surchargeMoney(row.vat_suggested) }}，原实际 {{ surchargeMoney(row.vat_declared) }}
      </div>
    </el-alert>
    <el-card shadow="never">
      <template #header>
        <PageHeader title="附加税申报" description="按实际所属期与申报依据核对；系统测算不是已申报或已缴款。">
          <template #actions>
            <el-button size="small" type="primary" @click="refresh">刷新</el-button>
          </template>
        </PageHeader>
      </template>
      <el-alert v-if="!factsReady && !loading" title="申报事实尚未核实，不能当作未申报或没有记录。请重新读取。" type="warning" :closable="false"/>
      <el-table :data="tableData" stripe style="width:100%" v-loading="loading">
        <template #empty><el-empty :description="factsReady?'已核实暂无附加税申报数据':'申报事实待核'" /></template>
        <el-table-column prop="period" label="所属期间" width="110" />
        <el-table-column label="申报表版本" width="130">
          <template #default="{ row }">
            <!-- 三态：新表 / 旧表 / 版本未记录（存量快照没记录过版本，不臆断） -->
            <el-tag
              :type="row.form_version === '2027' ? 'success' : (row.form_version === '2026' ? 'info' : 'warning')"
              size="small"
            >{{ row.form_version_label }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="日期范围" min-width="180">
          <template #default="{ row }">{{ row.period_range }}</template>
        </el-table-column>
        <el-table-column label="状态" width="110">
          <template #default="{ row }">
            <el-tag :type="row.status_tag" size="small">{{ row.status_label }}</el-tag>
            <div v-if="row.surcharge_basis_review_required">附加税的增值税原版本依据待核，不能认定已缴清。</div>
            <div v-if="row.status === 'cycle_conflict'">原属期：{{ row.cycle_conflict_periods.join('、') }}，请核对原始依据。</div>
          </template>
        </el-table-column>
        <el-table-column label="增值税（建议/实际）" width="170" align="right">
          <template #default="{ row }">
            <template v-if="row.status !== 'pending' && row.status !== 'cycle_conflict'">
              <div>建议 {{ formatMoney(row.vat_suggested) }}</div>
              <div v-if="row.vat_declared != null">
                实际 {{ formatMoney(row.vat_declared) }}
                <el-tag v-if="row.vat_diff !== '0.00'" type="warning" size="small">差 {{ row.vat_diff }}</el-tag>
              </div>
              <el-tag v-else type="warning" size="small">缺证待核</el-tag>
            </template>
            <span v-else>—</span>
          </template>
        </el-table-column>
        <el-table-column label="城建税" width="120" align="right">
          <template #default="{ row }">{{ surchargeMoney(row.urban_construction_tax) }}</template>
        </el-table-column>
        <el-table-column label="教育费附加" width="120" align="right">
          <template #default="{ row }">{{ surchargeMoney(row.education_surcharge) }}</template>
        </el-table-column>
        <el-table-column label="地方教育附加" width="120" align="right">
          <template #default="{ row }">{{ surchargeMoney(row.local_education_surcharge) }}</template>
        </el-table-column>
        <el-table-column label="合计" width="120" align="right">
          <template #default="{ row }"><span style="font-weight:700;">{{ surchargeMoney(row.total) }}</span></template>
        </el-table-column>
        <el-table-column label="申报日期" width="130">
          <template #default="{ row }">
            <template v-if="row.verification_status === 'verified' && row.declared_at">{{ row.declared_at.slice(0, 10) }}</template>
            <el-tag v-else-if="row.status === 'surcharge_declared'" type="warning" size="small">待核</el-tag>
            <span v-else>—</span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="240" align="center">
          <template #default="{ row }">
            <template v-if="row.status !== 'cycle_conflict'">
            <el-button v-if="!row.vat_id" size="small" type="primary" plain :disabled="!factsReady||!taxScope.account.currentLedgerWritable||opening" @click="openVatDeclare(row)">申报增值税</el-button>
            <el-button v-else size="small" plain :disabled="!factsReady||!taxScope.account.currentLedgerWritable||opening" @click="openVatDeclare(row)">新增增值税更正版本</el-button>
            <el-button v-if="row.surcharge_id" size="small" plain :disabled="!factsReady||!taxScope.account.currentLedgerWritable||opening" @click="openEdit(row)">新增附加税更正版本</el-button>
            <el-button v-else size="small" type="primary" plain :disabled="!factsReady||!taxScope.account.currentLedgerWritable||opening" @click="openEdit(row)">录入附加税</el-button>
            </template>
            <span v-else>待核，不重新申报</span>
            <el-button v-if="row.vat_id" size="small" link @click="showHistory(row,'vat')">增值税历史</el-button>
            <el-button v-if="row.surcharge_id" size="small" link @click="showHistory(row,'surcharge')">附加税历史</el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <el-dialog v-model="dialogVisible" :title="editingExisting ? '新增附加税更正版本' : '录入附加税'" width="min(540px, calc(100vw - 28px))" :close-on-click-modal="false">
      <FlowGuidance :title="editingExisting ? '核对原活动版本与实际更正事实' : '核对所属期与申报原件'" check>
        只填有依据的实际数据。这里只保存账本记录，不向税务平台提交，也不会付款。
      </FlowGuidance>
      <el-form :model="editForm" label-width="0">
        <FormGroup title="附加税信息" color="primary">
          <FormField label="所属期间" label-width="100px"><el-input :model-value="editForm.period" disabled /></FormField>
          <p v-if="editingExisting">原活动附加税版本 #{{ editForm.expected_current_id }}；原记录和原依据不删除。</p>
          <FormField label="实际VAT依据版本" label-width="100px"><el-select v-model="editForm.vat_declaration_id" placeholder="明确选择此附加税实际依据的VAT原版本" style="width:100%">
            <el-option v-for="version in vatBasisVersions" :key="version.id" :value="version.id"
              :label="'#'+version.id+' · '+(version.is_current?'当前':'历史')+' · 实际 '+surchargeMoney(version.vat_declared)" />
          </el-select></FormField>
          <p v-if="oldSurcharge?.vat_declaration_id">原附加版本基于 VAT #{{ oldSurcharge.vat_declaration_id }}，不能默认换到最新版本。</p>
          <FormField v-if="editingExisting" label="更正原因" label-width="100px"><el-input v-model="editForm.revision_reason" placeholder="按实际更正事实说明原因" type="textarea" /></FormField>
          <FormField label="城建税" label-width="100px"><el-input-number v-model="editForm.urban_construction_tax" :precision="2" :min="0" :step="0.01" style="width:100%;" controls-position="right" /></FormField>
          <FormField label="教育费附加" label-width="100px"><el-input-number v-model="editForm.education_surcharge" :precision="2" :min="0" :step="0.01" style="width:100%;" controls-position="right" /></FormField>
          <FormField label="地方教育附加" label-width="100px"><el-input-number v-model="editForm.local_education_surcharge" :precision="2" :min="0" :step="0.01" style="width:100%;" controls-position="right" /></FormField>
          <FormField label="备注" label-width="100px"><el-input v-model="editForm.notes" type="textarea" :rows="2" /></FormField>
          <FormField label="实际申报日期" label-width="100px">
            <el-date-picker v-model="editForm.declared_at" type="date" value-format="YYYY-MM-DD"
                            placeholder="缺证可留空，将标为待核" clearable style="width:100%;" />
          </FormField>
          <FormField label="证据来源" label-width="100px">
            <el-input v-model="editForm.source_evidence" placeholder="如：申报查询页（电子税务局）" clearable />
          </FormField>
        </FormGroup>
      </el-form>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" @click="handleSave" :loading="saving" :disabled="!canSaveSurcharge">{{ editingExisting ? '确认新增更正版本' : '保存附加税记录' }}</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="vatDialogVisible" :title="vatForm.force ? '新增增值税更正版本' : '登记增值税申报记录'" width="min(580px, calc(100vw - 28px))" :close-on-click-modal="false">
      <FlowGuidance title="区分系统建议与实际申报回执" check>
        这个窗口保存账本中的申报事实，不代替外部平台操作；没有证据时不要把建议值当实缴金额。
      </FlowGuidance>
      <dl class="vat-review-notes">
        <div><dt>系统建议</dt><dd>保存时锁定本期计算值，不等于实际申报数。</dd></div>
        <div><dt>实际申报</dt><dd>照回执录入，缺证可留空。缴款按实际申报数校验。</dd></div>
        <div v-if="vatForm.force"><dt>原活动版本 #{{ vatForm.expected_current_id }}</dt><dd>新增更正版本，原事实及其附加税引用保留；附加税依据可能需要重新核对。</dd></div>
      </dl>
      <el-form :model="vatForm" label-width="0">
        <FormGroup title="申报事实（可选录入，缺证留空）" color="primary">
          <FormField label="所属期间" label-width="100px"><el-input :model-value="vatForm.period" disabled /></FormField>
          <FormField v-if="vatForm.force" label="更正原因" label-width="100px"><el-input v-model="vatForm.revision_reason" placeholder="请按实际回执填写更正原因" type="textarea" /></FormField>
          <FormField label="实际申报应缴数" label-width="100px">
            <el-input-number v-model="vatForm.vat_declared" :precision="2" :min="0" :step="0.01"
                             style="width:100%;" controls-position="right" placeholder="留空＝缺证" />
          </FormField>
          <FormField label="实际申报日期" label-width="100px">
            <el-date-picker v-model="vatForm.declared_at" type="date" value-format="YYYY-MM-DD"
                            placeholder="可留空" clearable style="width:100%;" />
          </FormField>
          <FormField label="证据来源" label-width="100px">
            <el-input v-model="vatForm.source_evidence" placeholder="如：申报及缴款查询页（电子税务局）" clearable />
          </FormField>
        </FormGroup>

        <!-- 2027 版新表结构：仅在属期 >= 2027-01-01 时展示（公告 2026 年第 24 号） -->
        <FormGroup v-if="vatForm.form_2027" title="新表结构（2027 版，公告 2026 年第 24 号）" color="info">
          <el-alert
            type="info"
            :closable="false"
            show-icon
            title="本属期适用新表。缺口栏次显示「不适用」并给出原因，不显示 0——0 会被读成「申报了 0 元」。"
            style="margin-bottom:8px;"
          />
          <el-table :data="vatForm.form_2027.rows" size="small" style="width:100%">
            <el-table-column prop="row" label="行次" width="90" />
            <el-table-column label="金额 / 状态" min-width="180" align="right">
              <template #default="{ row }">
                <!-- 缺口显示原因，绝不渲染成 0 -->
                <el-tag v-if="row.amount === null" type="warning" size="small">
                  {{ row.display }}
                </el-tag>
                <span v-else>{{ formatMoney(row.amount) }}</span>
              </template>
            </el-table-column>
            <el-table-column label="说明" min-width="240">
              <template #default="{ row }">
                <span class="vat-gap-reason">{{ row.gapReason || '—' }}</span>
              </template>
            </el-table-column>
          </el-table>
          <div v-if="vatForm.form_2027.immediateRefundGaps.length" class="vat-gap-note">
            即征即退项目本期数：{{ vatForm.form_2027.immediateRefundGaps.length }} 个栏次不适用（本账套无即征即退业务）
          </div>
        </FormGroup>
      </el-form>
      <template #footer>
        <el-button @click="vatDialogVisible = false">取消</el-button>
        <el-button type="primary" @click="handleVatSave" :loading="savingVat" :disabled="!canSaveVat">{{ vatForm.force ? '确认新增更正版本' : '保存申报记录' }}</el-button>
      </template>
    </el-dialog>
    <el-dialog v-model="historyVisible" :title="historyTitle" width="min(900px, calc(100vw - 28px))">
      <TaxVersionHistory v-if="historyReady" :kind="historyKind" :rows="historyRows"/>
      <el-alert v-else title="版本历史尚未核实" type="warning" :closable="false" />
    </el-dialog>
  </div>
</template>

<script setup>
import FlowGuidance from '../components/FlowGuidance.vue'
import { ref, shallowRef, computed,watch } from 'vue'
import { ElMessage,ElMessageBox } from 'element-plus'
import { formatMoney } from '../utils/format'
import { handleError } from '../utils/errorHandler'
import { useTaxVersionScope,sameTaxMoney,taxDay,taxFactText,findSavedDeclarationVersion } from '../composables/useTaxVersionScope'
import TaxVersionHistory from '../components/TaxVersionHistory.vue'
import {
  getPendingDeclarations, getDeclarations, declareSurcharge, declareVAT, fromVatDeclarationRows,
  formVersionLabel, fromVatForm2027,
} from '../api/taxDeclaration'
import { decodeList } from '../composables/readResource'
import AccountingTip from '../components/AccountingTip.vue'
import FormGroup from '../components/FormGroup.vue'
import FormField from '../components/FormField.vue'
import StatCards from '../components/StatCards.vue'
import PageHeader from '../components/PageHeader.vue'

const taxScope=useTaxVersionScope()
const factsReady=ref(false),opening=ref(false)
const historyVisible=ref(false),historyReady=ref(false),historyKind=ref('vat'),historyRows=ref([]),historyTitle=ref('')
const oldVat=ref(null),oldSurcharge=ref(null),vatBasisVersions=ref([])
// The dialogs keep their rendered slots after closing. A null plain variable
// would short-circuit the computed save gate and lose all reactive dependencies.
const vatScope=shallowRef(null),surchargeScope=shallowRef(null)
let readGeneration=0
const loading = ref(false)
const pending = ref([])
const declared = ref([])
const dialogVisible = ref(false)
const saving = ref(false)
const EMPTY_SURCHARGE_DETAIL = {
  urban_construction_tax: null,
  education_surcharge: null,
  local_education_surcharge: null,
}
const editForm = ref({
  period: '',
  ...EMPTY_SURCHARGE_DETAIL,
  notes: '',
  declared_at: null,
  source_evidence: '',
})

function surchargeMoney(value) {
  return value == null ? '—' : formatMoney(value)
}

const legacyRows = computed(() => declared.value.filter(row => row.legacy_period === true))
const pendingCount = computed(() => factsReady.value?pending.value.filter(p => !p.surcharge_declared).length:'待核')
const declaredCount = computed(() => factsReady.value?declared.value.filter(d => d.surcharge_declaration_id!=null).length:'待核')

const tableData = computed(() => {
  const map = {}
  for (const d of declared.value) map[d.period] = d
  if(!factsReady.value)return []
  return pending.value.map(p => {
    const d = map[p.period]
    let status_tag = 'danger'
    let status_label = '待申报增值税'
    if (p.status === 'cycle_conflict') { status_label = '周期待核'; status_tag = 'warning' }
    else if (p.status === 'vat_declared') { status_label = '待录入附加税'; status_tag = 'warning' }
    else if (p.status === 'surcharge_declared') { status_label = d?.surcharge_basis_review_required?'附加依据待核':'已登记申报'; status_tag = d?.surcharge_basis_review_required?'warning':'success' }
    else { status_label = '待申报增值税'; status_tag = 'danger' }
    // 增值税双轨：vat_suggested=系统建议，vat_declared=实际申报数。
    // 后端分层字段名由 api/taxDeclaration.js 的 fromVatDeclarationRow 翻译，页面只说业务名。
    // 缺证一律 null：`0` 表示「申报了 0 元」，与「没录」不是一件事。
    const vat_suggested = d ? d.vat_suggested : null
    const vat_declared = d ? d.vat_declared : null
    const surchargeDetail = (d && d.surcharge_detail) || EMPTY_SURCHARGE_DETAIL
    const surchargeTotal = d ? d.surcharge_total : null
    return {
      period: p.period,
      vat_id:d?.id??null,surcharge_id:d?.surcharge_declaration_id??null,
      surcharge_basis_review_required:d?.surcharge_basis_review_required===true,
      period_range: `${(p.period_start || '').slice(0, 10)} ~ ${(p.period_end || '').slice(0, 10)}`,
      status: p.status, status_label, status_tag,
      cycle_conflict_periods: p.cycle_conflict_periods || [],
      vat_suggested,
      vat_declared,
      // 只有两个数都取到才给差额：缺一项算差额等于用 0 顶替未知
      vat_diff: vat_suggested != null && vat_declared != null
        ? (vat_suggested - vat_declared).toFixed(2) : null,
      ...surchargeDetail,
      total: surchargeTotal,
      declared_at: d ? (d.surcharge_declared_at || null) : null,
      verification_status: d ? (d.surcharge_verification_status || null) : null,
      source_evidence: d ? (d.surcharge_source_evidence || '') : '',
      notes: d ? (d.surcharge_notes || '') : '',
      vat_declared_at: d ? (d.vat_declared_at || null) : null,
      vat_source_evidence: d ? (d.vat_source_evidence || '') : '',
      vat_verification_status: d ? (d.vat_verification_status || null) : null,
      // 申报表版本：'2027' 新表 / '2026' 旧表 / null 版本未记录（存量快照）
      form_version: d ? (d.form_version || null) : null,
      form_version_label: formVersionLabel(d ? d.form_version : null),
    }
  })
})

const editingExisting=ref(false),vatDialogVisible=ref(false),savingVat=ref(false)
const vatForm=ref({period:'',vat_declared:null,declared_at:null,source_evidence:'',force:false,form_2027:null,revision_reason:'',expected_current_id:null})
const canSaveVat=computed(()=>taxScope.same(vatScope.value)&&taxScope.account.currentLedgerWritable&&!savingVat.value&&
  (!vatForm.value.force||(vatForm.value.expected_current_id!=null&&vatForm.value.revision_reason.trim()&&vatForm.value.source_evidence.trim())))
const canSaveSurcharge=computed(()=>taxScope.same(surchargeScope.value)&&taxScope.account.currentLedgerWritable&&!saving.value&&
  vatBasisVersions.value.some(row=>row.id===editForm.value.vat_declaration_id)&&
  [editForm.value.urban_construction_tax,editForm.value.education_surcharge,editForm.value.local_education_surcharge].every(value=>value!=null&&Number.isFinite(value)&&value>=0)&&
  (!editingExisting.value||(editForm.value.expected_current_id!=null&&editForm.value.source_evidence.trim()&&editForm.value.revision_reason.trim())))

async function showHistory(row,kind){
  const scope=taxScope.capture()
  historyKind.value=kind;historyTitle.value=row.period+' '+(kind==='vat'?'增值税':'附加税')+'版本历史';historyReady.value=false;historyRows.value=[];historyVisible.value=true
  try{const history=await taxScope.versions(kind,row.period,scope);if(taxScope.same(scope)){historyRows.value=history.rows;historyReady.value=true}}
  catch(e){if(taxScope.same(scope))handleError(e,{defaultMsg:'申报版本读取失败'})}
}
async function openVatDeclare(row){
  if(opening.value||!factsReady.value||!taxScope.account.currentLedgerWritable)return
  const scope=taxScope.capture();opening.value=true
  try{
    const actual=await taxScope.versions('vat',row.period,scope)
    if(!taxScope.same(scope))return
    if((actual.current?.id??null)!==row.vat_id){ElMessage.warning('原活动申报版本已变化，请重新读取后开始操作');await refresh();return}
    oldVat.value=actual.current;vatScope.value=scope
    vatForm.value={period:row.period,vat_declared:actual.current?.vat_declared==null?null:Number(actual.current.vat_declared),
      declared_at:null,source_evidence:'',revision_reason:'',expected_current_id:actual.current?.id??null,
      force:Boolean(actual.current),form_2027:row.form_2027?fromVatForm2027(row.form_2027):null}
    vatDialogVisible.value=true
  }catch(e){if(taxScope.same(scope))handleError(e,{defaultMsg:'申报原活动版本待核'})}
  finally{opening.value=false}
}
async function openEdit(row){
  if(opening.value||!factsReady.value||!taxScope.account.currentLedgerWritable)return
  const scope=taxScope.capture();opening.value=true
  try{
    const {basis:vat,original:actual}=await taxScope.surchargeVersions(row.period,scope)
    if(!taxScope.same(scope))return
    if((actual.current?.id??null)!==row.surcharge_id){ElMessage.warning('附加税原活动版本已变化，请重新读取');await refresh();return}
    if(!vat.rows.length){ElMessage.warning('尚未核实对应增值税申报原版本，不能录入附加税');return}
    vatBasisVersions.value=vat.rows;oldSurcharge.value=actual.current;editingExisting.value=Boolean(actual.current);surchargeScope.value=scope
    const current=actual.current,numberOrNull=value=>value==null?null:Number(value)
    editForm.value={period:row.period,vat_declaration_id:null,expected_current_id:current?.id??null,revision_reason:'',
      urban_construction_tax:numberOrNull(current?.urban_construction_tax),education_surcharge:numberOrNull(current?.education_surcharge),
      local_education_surcharge:numberOrNull(current?.local_education_surcharge),
      notes:current?.notes||'',declared_at:null,source_evidence:''}
    dialogVisible.value=true
  }catch(e){if(taxScope.same(scope))handleError(e,{defaultMsg:'附加税及VAT原版本待核'})}
  finally{opening.value=false}
}
async function checkVersion(kind,scope,result,payload,verify){
  const read=await taxScope.versions(kind,payload.period,scope)
  if(!taxScope.same(scope))return
  const saved=findSavedDeclarationVersion(read.rows,result)
  if(saved&&verify(saved)){
    if(saved.is_current&&(saved.supersedes_id??null)===(payload.expected_current_id??null))
      ElMessage.success('已重新读取并核实本地申报事实版本 #'+saved.id+'，没有向税务平台提交或付款。')
    else ElMessage.warning('已核实原次版本 #'+saved.id+' 已保存为历史；当前活动版本请另核对，不重复申报。')
  }else ElMessage.warning('申报请求已返回，但真实版本尚未核实；请先读取历史，不要重复提交。')
  await refresh()
}
async function handleVatSave(){
  const scope=vatScope.value,f={...vatForm.value}
  if(!canSaveVat.value||!taxScope.same(scope)||savingVat.value)return
  try{
    await ElMessageBox.confirm([f.period+' 增值税',f.force?'原活动事实 #'+f.expected_current_id+'：'+taxFactText(oldVat.value?.vat_declared):'首次登记',
      '本次实际申报额 '+taxFactText(f.vat_declared),'实际日期 '+taxFactText(f.declared_at),'依据 '+taxFactText(f.source_evidence),
      ...(f.force?['更正原因 '+f.revision_reason,'原申报及原附加税关联保留；须核实附加税依据。']:[])].join('\n'),
      '确认账本中的实际申报事实',{confirmButtonText:'确认保存事实',cancelButtonText:'取消',type:'warning'})
  }catch{return}
  if(!canSaveVat.value||!taxScope.same(scope)||JSON.stringify(f)!==JSON.stringify(vatForm.value))return
  savingVat.value=true
  try{
    const result=await declareVAT(f.period,f,f.force,scope.headers)
    if(!taxScope.same(scope))return
    vatDialogVisible.value=false
    await checkVersion('vat',scope,result,f,row=>sameTaxMoney(row.vat_declared,f.vat_declared)&&taxDay(row.declared_at)===taxDay(f.declared_at)
      &&(row.source_evidence||'')===(f.source_evidence||'')&&(!f.force||row.revision_reason===f.revision_reason))
  }catch(e){if(taxScope.same(scope)){vatDialogVisible.value=false;handleError(e,{defaultMsg:'申报结果待核，请读取原次版本避免重复提交'});await refresh()}}
  finally{savingVat.value=false}
}
async function handleSave(){
  const scope=surchargeScope.value,f={...editForm.value}
  if(!canSaveSurcharge.value||!taxScope.same(scope)||saving.value)return
  try{
    await ElMessageBox.confirm([f.period+' 附加税',editingExisting.value?'原活动版本 #'+f.expected_current_id+'，VAT #'+taxFactText(oldSurcharge.value?.vat_declaration_id):'首次登记',
      '本次明确依据 VAT #'+f.vat_declaration_id,'城建税 '+f.urban_construction_tax+'；教育附加 '+f.education_surcharge+'；地方附加 '+f.local_education_surcharge,
      '实际申报日期 '+taxFactText(f.declared_at),'依据 '+taxFactText(f.source_evidence),...(editingExisting.value?['更正原因 '+f.revision_reason]:[])].join('\n'),
      '确认完整附加税版本',{confirmButtonText:'确认保存事实',cancelButtonText:'取消',type:'warning'})
  }catch{return}
  if(!canSaveSurcharge.value||!taxScope.same(scope)||JSON.stringify(f)!==JSON.stringify(editForm.value))return
  saving.value=true
  try{
    const result=await declareSurcharge(f.period,f,scope.headers)
    if(!taxScope.same(scope))return
    dialogVisible.value=false
    await checkVersion('surcharge',scope,result,f,row=>row.vat_declaration_id===f.vat_declaration_id&&taxDay(row.declared_at)===taxDay(f.declared_at)
      &&sameTaxMoney(row.urban_construction_tax,f.urban_construction_tax)&&sameTaxMoney(row.education_surcharge,f.education_surcharge)
      &&sameTaxMoney(row.local_education_surcharge,f.local_education_surcharge)&&(row.source_evidence||'')===(f.source_evidence||'')
      &&(!editingExisting.value||row.revision_reason===f.revision_reason))
  }catch(e){if(taxScope.same(scope)){dialogVisible.value=false;handleError(e,{defaultMsg:'附加税结果待核，请读取原次版本避免重复提交'});await refresh()}}
  finally{saving.value=false}
}
const fetchData=async()=>{
  const scope=taxScope.capture(),run=++readGeneration
  loading.value=true;factsReady.value=false;pending.value=[];declared.value=[]
  if(!scope.headers._boundLedgerUid){loading.value=false;return}
  try{
    const [p,d]=await Promise.all([getPendingDeclarations(scope.headers),getDeclarations(scope.headers)])
    if(!taxScope.same(scope)||run!==readGeneration)return
    pending.value=decodeList(p,{label:'待申报期间'});declared.value=fromVatDeclarationRows(d);factsReady.value=true
  }catch(e){if(taxScope.same(scope)&&run===readGeneration)handleError(e,{defaultMsg:'加载申报事实失败，不应认定未申报'})}
  finally{if(taxScope.same(scope)&&run===readGeneration)loading.value=false}
}
const refresh=()=>fetchData()
watch(taxScope.key,()=>{
  dialogVisible.value=false;vatDialogVisible.value=false;historyVisible.value=false
  vatScope.value=null;surchargeScope.value=null;vatBasisVersions.value=[];oldVat.value=null;oldSurcharge.value=null
  fetchData()
},{immediate:true})

</script>

<style scoped>
.vat-review-notes { margin: var(--spacing-2) 0 var(--spacing-3); }
.vat-review-notes div {
  display: grid;
  grid-template-columns: 5em minmax(0, 1fr);
  gap: var(--spacing-2);
  padding: 4px 0;
  border-block-start: 1px solid var(--border-lighter);
  font-size: 14px;
  line-height: 1.55;
}
.vat-review-notes dt { font-weight: 600; color: var(--text-primary); }
.vat-review-notes dd { margin: 0; color: var(--text-secondary); }

.vat-gap-reason {
  color: var(--el-text-color-secondary);
  font-size: 12px;
  line-height: 1.5;
}
.vat-gap-note {
  margin-top: 8px;
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
</style>
