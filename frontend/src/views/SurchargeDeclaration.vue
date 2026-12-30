<template>
  <div>
    <AccountingTip page="surcharge" />
    <StatCards :items="[
      { label: '待申报期间', value: pendingCount, color: 'warning' },
      { label: '已申报', value: declaredCount, color: 'success' },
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
      <el-table :data="tableData" stripe style="width:100%" v-loading="loading">
        <template #empty><el-empty description="暂无附加税申报数据" /></template>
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
            <el-button v-if="row.status === 'pending'" size="small" type="primary" plain @click="openVatDeclare(row)">申报增值税</el-button>
            <el-button v-else size="small" plain @click="openVatDeclare(row)">增值税订正</el-button>
            <el-button v-if="row.status === 'surcharge_declared'" size="small" plain @click="openEdit(row)">附加税订正</el-button>
            <el-button v-else size="small" type="primary" plain @click="openEdit(row)">录入附加税</el-button>
            </template>
            <span v-else>待核，不重新申报</span>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <el-dialog v-model="dialogVisible" :title="editingExisting ? '附加税订正（覆盖重建）' : '录入附加税'" width="min(540px, calc(100vw - 28px))" :close-on-click-modal="false">
      <FlowGuidance :title="editingExisting ? '确认这是该属期的订正' : '核对所属期与申报原件'" check>
        只填有依据的实际数据。这里只保存账本记录，不向税务平台提交，也不会付款。
      </FlowGuidance>
      <el-form :model="editForm" label-width="0">
        <FormGroup title="附加税信息" color="primary">
          <FormField label="所属期间" label-width="100px"><el-input :model-value="editForm.period" disabled /></FormField>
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
        <el-button type="primary" @click="handleSave" :loading="saving">{{ editingExisting ? '保存本地订正' : '保存附加税记录' }}</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="vatDialogVisible" :title="vatForm.force ? '增值税订正（覆盖重建）' : '登记增值税申报记录'" width="min(580px, calc(100vw - 28px))" :close-on-click-modal="false">
      <FlowGuidance title="区分系统建议与实际申报回执" check>
        这个窗口保存账本中的申报事实，不代替外部平台操作；没有证据时不要把建议值当实缴金额。
      </FlowGuidance>
      <dl class="vat-review-notes">
        <div><dt>系统建议</dt><dd>保存时锁定本期计算值，不等于实际申报数。</dd></div>
        <div><dt>实际申报</dt><dd>照回执录入，缺证可留空。缴款按实际申报数校验。</dd></div>
        <div v-if="vatForm.force"><dt>本地订正</dt><dd>会重建本期申报快照，不自动把差异调平。</dd></div>
      </dl>
      <el-form :model="vatForm" label-width="0">
        <FormGroup title="申报事实（可选录入，缺证留空）" color="primary">
          <FormField label="所属期间" label-width="100px"><el-input :model-value="vatForm.period" disabled /></FormField>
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
        <el-button type="primary" @click="handleVatSave" :loading="savingVat">{{ vatForm.force ? '保存本地订正' : '保存申报记录' }}</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import FlowGuidance from '../components/FlowGuidance.vue'
import { ref, computed } from 'vue'
import { ElMessage } from 'element-plus'
import { formatMoney } from '../utils/format'
import { handleError } from '../utils/errorHandler'
import { useAccountAwareData } from '../composables/useAccountAwareData'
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
const pendingCount = computed(() => pending.value.filter(p => !p.surcharge_declared).length)
const declaredCount = computed(() => pending.value.filter(p => p.surcharge_declared).length)

const tableData = computed(() => {
  const map = {}
  for (const d of declared.value) map[d.period] = d
  return pending.value.map(p => {
    const d = map[p.period]
    let status_tag = 'danger'
    let status_label = '待申报增值税'
    if (p.status === 'cycle_conflict') { status_label = '周期待核'; status_tag = 'warning' }
    else if (p.status === 'vat_declared') { status_label = '待录入附加税'; status_tag = 'warning' }
    else if (p.status === 'surcharge_declared') { status_label = '已申报'; status_tag = 'success' }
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

const editingExisting = ref(false)

const openEdit = (row) => {
  editingExisting.value = row.status === 'surcharge_declared'
  editForm.value = {
    period: row.period,
    // 订正预填本期金额：后端按「本次提交即完整事实」整表更新，留 0 会把金额冲掉
    urban_construction_tax: row.urban_construction_tax,
    education_surcharge: row.education_surcharge,
    local_education_surcharge: row.local_education_surcharge,
    notes: row.notes || '',
    // 只有已核实记录才预填日期/证据：旧记录 declared_at 可能只是录入时间，
    // 预填回传会让后端把它当成实际申报日并翻成已核实
    declared_at: row.verification_status === 'verified' ? row.declared_at : null,
    source_evidence: row.verification_status === 'verified' ? row.source_evidence : '',
  }
  dialogVisible.value = true
}

// ── 增值税申报/订正（#133 双轨）──
const vatDialogVisible = ref(false)
const savingVat = ref(false)
const vatForm = ref({ period: '', vat_declared: null, declared_at: null, source_evidence: '', force: false, form_2027: null })

const openVatDeclare = (row) => {
  vatForm.value = {
    period: row.period,
    vat_declared: row.vat_declared != null ? row.vat_declared : null,
    // 订正预填已核实证据；待核行留空，避免把缺证时的占位日期重新存成实际申报日
    declared_at: row.vat_verification_status === 'verified' ? row.vat_declared_at : null,
    source_evidence: row.vat_verification_status === 'verified' ? row.vat_source_evidence : '',
    force: row.status !== 'pending',
    // 新表结构随申报返回；属期 < 2027-01-01 时为 null，不渲染
    form_2027: row.form_2027 ? fromVatForm2027(row.form_2027) : null,
  }
  vatDialogVisible.value = true
}

const handleVatSave = async () => {
  const f = vatForm.value
  savingVat.value = true
  try {
    await declareVAT(f.period, {
      vat_declared: f.vat_declared,
      declared_at: f.declared_at,
      source_evidence: f.source_evidence,
    }, f.force)
    ElMessage.success(f.vat_declared != null
      ? `增值税申报成功（实际申报 ${f.vat_declared.toFixed(2)} 元，已核实）`
      : '增值税申报成功（未录入实际申报数，已标待核；缴款按系统建议值）')
    vatDialogVisible.value = false
    await refresh()
  } catch (e) { handleError(e, { defaultMsg: '增值税申报失败' }) }
  finally { savingVat.value = false }
}

const handleSave = async () => {
  const f = editForm.value
  const amounts = [f.urban_construction_tax, f.education_surcharge, f.local_education_surcharge]
  if (amounts.some(value => value == null || !Number.isFinite(value))) {
    ElMessage.warning('请明确填写三项金额；确认没有该项时显式填 0')
    return
  }
  if (amounts.every(value => value <= 0)) {
    ElMessage.warning('至少有一项附加税金额大于 0')
    return
  }
  saving.value = true
  try {
    await declareSurcharge(f.period, {
      // 业务字段名；后端分层字段后缀由 api/taxDeclaration.js 的 toSurchargePayload 一处翻译
      urban_construction_tax: f.urban_construction_tax,
      education_surcharge: f.education_surcharge,
      local_education_surcharge: f.local_education_surcharge,
      notes: f.notes,
      declared_at: f.declared_at,
      source_evidence: f.source_evidence,
    })
    ElMessage.success(f.declared_at ? '附加税录入成功（已核实）' : '附加税录入成功（未提供申报日期，已标待核）')
    dialogVisible.value = false
    await refresh()
  } catch (e) { handleError(e, { defaultMsg: '附加税录入失败' }) }
  finally { saving.value = false }
}

const fetchData = async () => {
  loading.value = true
  try {
    const [p, d] = await Promise.all([getPendingDeclarations(), getDeclarations()])
    pending.value = decodeList(p, { label: '待申报期间' })
    declared.value = fromVatDeclarationRows(d)
  } catch (e) { handleError(e, { defaultMsg: '加载附加税数据失败' }) }
  finally { loading.value = false }
}

const refresh = () => fetchData()

useAccountAwareData(fetchData)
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
