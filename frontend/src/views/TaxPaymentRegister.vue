<template>
  <div>
    <div v-if="route.query.from === 'guide'" class="from-guide">
      <el-button link type="primary" @click="$router.back()">← 返回办税引导</el-button>
      <span>所属期 {{ route.query.guidePeriod || '未带' }}</span>
    </div>
    <StatCards :items="[
      { label: '登记行', value: listExpected ? registrations.length : '未取得', color: 'primary' },
      { label: '待核登记', value: listExpected ? pendingCount : '未取得', color: 'warning' },
      { label: '未匹配差异', value: unmatchedCount ?? '未取得', color: 'danger' }
    ]" />

    <el-card shadow="never" class="register-card">
      <template #header>
        <PageHeader title="税务缴款登记" description="先按所属期找原登记，再核实日期与凭据；登记事实不生成付款或凭证。">
          <template #actions>
            <el-button size="small" type="primary" @click="openCreate">登记缴款</el-button>
            <el-button size="small" @click="refresh">刷新</el-button>
          </template>
        </PageHeader>
      </template>
      <p class="register-hint">
        登记的是外部缴款事实（登记≠过账）：不生成凭证、不写付款；金额、税款所属期、
        税务查询日期、个人付款日期各自保留，未核实的字段标「待核」；双日期不同且未确认时
        即使字段齐全也标「日期关系待核」，确认后才允许转正式缴款。
      </p>
      <el-alert v-if="paymentTaxTypeError" type="error" :closable="false" show-icon :title="paymentTaxTypeError" />
      <p v-if="periodFilter" class="register-filter" data-testid="register-period-filter">
        已按税款所属期「{{ periodFilter }}」过滤
        <el-button size="small" link @click="clearPeriodFilter">清除过滤</el-button>
      </p>
      <el-table :data="registrations" stripe>
        <template #empty>
          <ReadFeedback :status="registerResource.status.value" :empty="registerResource.empty.value"
            error-text="缴款登记没读到，不能当作没有登记。" empty-text="当前查询没有缴款登记。"
            @retry="refresh" />
        </template>
        <el-table-column prop="id" label="#" width="60" />
        <el-table-column label="税种" width="100">
          <template #default="{ row }">{{ taxTypeLabel(row.tax_type) }}</template>
        </el-table-column>
        <el-table-column prop="tax_period" label="税款所属期" width="100" />
        <el-table-column label="实缴金额" width="110" align="right">
          <template #default="{ row }">{{ formatMoney(row.amount) }}</template>
        </el-table-column>
        <el-table-column label="申报口径金额" width="120" align="right">
          <template #default="{ row }">
            <span v-if="row.declared_amount == null" class="register-pending">待核</span>
            <span v-else>{{ formatMoney(row.declared_amount) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="税务查询日" width="110">
          <template #default="{ row }">{{ row.tax_office_query_date || '—' }}</template>
        </el-table-column>
        <el-table-column label="个人付款日" width="110">
          <template #default="{ row }">{{ row.personal_payment_date || '—' }}</template>
        </el-table-column>
        <el-table-column label="实际付款人" width="110">
          <template #default="{ row }">{{ row.payer_name || '—' }}</template>
        </el-table-column>
        <el-table-column label="待核字段" min-width="160">
          <template #default="{ row }">
            <template v-if="row.unverified_fields?.length">
              <el-tag v-for="field in row.unverified_fields" :key="field" type="warning" size="small" class="register-tag">
                {{ registrationFieldLabel(field) }}
              </el-tag>
            </template>
            <el-tag v-else type="success" size="small">已核实</el-tag>
            <el-tag v-if="dateRelationStatusLabel(row.date_relation_status)"
                    :type="row.date_relation_status === 'pending' ? 'warning' : 'success'"
                    size="small" class="register-tag">
              {{ dateRelationStatusLabel(row.date_relation_status) }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="100">
          <template #default="{ row }">
            <el-tag :type="row.status === 'converted' ? 'success' : 'info'" size="small">
              {{ registrationStatusLabel(row.status) }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="90" align="center">
          <template #default="{ row }">
            <el-button size="small" plain @click="openCorrect(row)">核实订正</el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <el-card shadow="never" class="register-card">
      <template #header><PageHeader title="期末税务差异（申报 vs 实缴）" /></template>
      <TaxPaymentDifferenceBlock @loaded="onDiffLoaded" @unavailable="onDiffLoaded(null)" />
    </el-card>

    <el-dialog v-model="dialogVisible" :title="editingId ? '核实订正（填值即移出待核）' : '登记缴款'"
               width="560px" :close-on-click-modal="false">
      <FlowGuidance data-testid="tax-register-next" :title="editingId ? '核实已有登记的待核项目' : '登记已经发生的缴款事实，不再次付款'" check>
        请按真实单据分别确认税款所属期、税务查询和个人付款日期。证据缺失保留待核，不替换任一日期。
      </FlowGuidance>
      <el-form :model="form" label-width="110px">
        <FormGroup title="缴款事实" color="primary">
          <FormField label="税种" label-width="110px">
            <el-select v-model="form.tax_type" :disabled="!!editingId || !!paymentTaxTypeError" style="width:100%;">
              <el-option v-for="item in paymentTaxTypeOptions" :key="item.value" :label="item.label" :value="item.value" />
            </el-select>
          </FormField>
          <FormField label="税款所属期" label-width="110px">
            <el-input v-model="form.tax_period" :disabled="!!editingId"
                      placeholder="YYYY-MM / YYYY-Qn / YYYY（年度汇算清缴）" />
          </FormField>
          <FormField label="实缴金额" label-width="110px">
            <el-input-number v-model="form.amount" :precision="2" :min="0" :step="0.01"
                             :disabled="!!editingId" style="width:100%;" controls-position="right" />
          </FormField>
          <FormField label="申报口径金额" label-width="110px">
            <el-input-number v-model="form.declared_amount" :precision="2" :min="0" :step="0.01"
                             style="width:100%;" controls-position="right" placeholder="缺证留空＝待核" />
          </FormField>
          <FormField label="税务查询日期" label-width="110px">
            <el-date-picker v-model="form.tax_office_query_date" type="date" value-format="YYYY-MM-DD"
                            placeholder="电子税务局查得的缴款日，可留空" clearable style="width:100%;" />
          </FormField>
          <FormField label="个人付款日期" label-width="110px">
            <el-date-picker v-model="form.personal_payment_date" type="date" value-format="YYYY-MM-DD"
                            placeholder="与税务查询日并存，不覆盖任何一方" clearable style="width:100%;" />
          </FormField>
          <FormField label="实际付款人" label-width="110px">
            <el-input v-model="form.payer_name" placeholder="自由填写，可留空" />
          </FormField>
          <FormField label="实缴来源证据" label-width="110px">
            <el-input v-model="form.source_evidence" placeholder="如：电子税务局缴款回执" clearable />
          </FormField>
          <FormField label="申报来源证据" label-width="110px">
            <el-input v-model="form.declared_source_evidence" placeholder="如：申报查询页截图" clearable />
          </FormField>
          <FormField label="申报日期" label-width="110px">
            <el-date-picker v-model="form.declared_date" type="date" value-format="YYYY-MM-DD"
                            placeholder="申报表口径金额对应的申报日，可留空" clearable style="width:100%;" />
          </FormField>
          <FormField v-if="editingId" label="日期关系确认" label-width="110px">
            <el-input v-model="form.date_relation_note" type="textarea" :rows="2"
                      placeholder="双日期不同时：确认两个日期各自真实后写明核对依据，填写后才允许转正式缴款" />
          </FormField>
        </FormGroup>
      </el-form>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" @click="handleSave" :loading="saving">
          {{ editingId ? '确认订正' : '确认登记' }}
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import FlowGuidance from '../components/FlowGuidance.vue'
// 税务缴款登记页（#289）：事实层 CRUD + 三口径差异展示。只展示不调平。
import { ref, computed, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { formatMoney } from '../utils/format'
import { handleError } from '../utils/errorHandler'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import {
  getPaymentRegistrations, createPaymentRegistration, correctPaymentRegistration, fromRegistrationRows,
} from '../api/taxDeclaration'
import {
  dateRelationStatusLabel, registrationFieldLabel, registrationStatusLabel,
} from '../utils/taxPayment'
import { useEnumsStore } from '../stores/enums'
import TaxPaymentDifferenceBlock from '../components/TaxPaymentDifferenceBlock.vue'
import FormGroup from '../components/FormGroup.vue'
import FormField from '../components/FormField.vue'
import StatCards from '../components/StatCards.vue'
import PageHeader from '../components/PageHeader.vue'
import ReadFeedback from '../components/ReadFeedback.vue'
import { useAccountStore } from '../stores/account'
import { httpReadResource } from '../composables/readAdapters'
import { RESOURCE_SUCCESS } from '../composables/readResource'

// 缴款税种值集与标签唯一出处 /api/enums 的 payment_tax_type 域（#374）：
// 前端不维护本地税种表，知识域 knowledge_tax_type 是另一个命名空间，不合并。
const enumsStore = useEnumsStore()
const paymentTaxTypeOptions = computed(() => {
  if (enumsStore.status !== 'success') return []
  try { return enumsStore.domainOptions('payment_tax_type') } catch { return [] }
})
const paymentTaxTypeError = computed(() => {
  if (enumsStore.status === 'loading') return ''
  if (enumsStore.status === 'error') return enumsStore.errorMessage || '系统选项加载失败'
  try { enumsStore.domainOptions('payment_tax_type'); return '' } catch (error) { return error.message }
})
const taxTypeLabel = value => {
  if (enumsStore.status === 'loading') return '税种加载中'
  if (paymentTaxTypeError.value) return '税种待核实'
  return paymentTaxTypeOptions.value.find(option => option.value === value)?.label ?? '未知税种'
}

// 业务字段名；后端分层字段后缀由 api/taxDeclaration.js 的 toRegistration* 一处翻译
const EMPTY_FORM = {
  tax_type: 'income_tax', tax_period: '', amount: null,
  declared_amount: null, tax_office_query_date: null,
  personal_payment_date: null, payer_name: '',
  source_evidence: '', declared_source_evidence: '', declared_date: null,
  date_relation_note: '',
}

const saving = ref(false)
const accountStore = useAccountStore()
const dialogVisible = ref(false)
const editingId = ref(null)
const unmatchedCount = ref(null)
const form = ref({ ...EMPTY_FORM })

const onDiffLoaded = summary => { unmatchedCount.value = summary?.unmatched ?? null }

// 链接参数 ?period= 进入期间筛选（后端 /tax/payment-registrations 支持 tax_period 过滤）；
// 路由参数变化（含清除过滤）时跟随并重新拉取
const route = useRoute()
const router = useRouter()
const periodFilter = ref(route.query.period ? String(route.query.period) : '')
watch(() => route.query.period, value => {
  periodFilter.value = value ? String(value) : ''
  fetchData()
})
const clearPeriodFilter = () => {
  router.replace({ query: { ...route.query, period: undefined } })
}

// 日期关系待核独立于字段级待核：字段填齐但双日期未确认的行也计入待核登记
const pendingCount = computed(() => registrations.value.filter(
  row => row.verification_status === 'pending' || row.date_relation_status === 'pending').length)

const registerResource = httpReadResource({
  request: () => getPaymentRegistrations(periodFilter.value ? { tax_period: periodFilter.value } : {}),
  key: () => `${accountStore.currentAccountId}|${periodFilter.value}`,
  decode: fromRegistrationRows,
  isEmpty: rows => rows.length === 0,
  label: '缴款登记',
})
const listExpected = computed(() => registerResource.status.value === RESOURCE_SUCCESS)
const registrations = computed(() => listExpected.value ? registerResource.data.value : [])
const fetchData = () => registerResource.reload()

const refresh = () => fetchData()
useAccountAwareData(fetchData)

const openCreate = () => {
  editingId.value = null
  form.value = { ...EMPTY_FORM }
  dialogVisible.value = true
}

const openCorrect = row => {
  editingId.value = row.id
  form.value = {
    tax_type: row.tax_type,
    tax_period: row.tax_period,
    amount: row.amount,
    // 只预填已核实的证据字段：待核字段留空，避免把旧占位值当作已核实事实回存
    declared_amount: row.declared_amount,
    tax_office_query_date: row.tax_office_query_date,
    personal_payment_date: row.personal_payment_date,
    payer_name: row.payer_name || '',
    source_evidence: row.source_evidence || '',
    declared_source_evidence: row.declared_source_evidence || '',
    declared_date: row.declared_date,
    date_relation_note: row.date_relation_note || '',
  }
  dialogVisible.value = true
}

const handleSave = async () => {
  const f = form.value
  if (!f.tax_period?.trim()) { ElMessage.warning('请填写税款所属期'); return }
  if (f.amount == null && !editingId.value) { ElMessage.warning('请填写实缴金额'); return }
  saving.value = true
  try {
    if (editingId.value) {
      // 核实订正只传待核范围字段：amount/税种/属期是既成事实，不在订正范围。
      // 空字段过滤与分层字段改名统一在 api/taxDeclaration.js 的 correctPaymentRegistration 内做。
      await correctPaymentRegistration(editingId.value, {
        declared_amount: f.declared_amount,
        tax_office_query_date: f.tax_office_query_date,
        personal_payment_date: f.personal_payment_date,
        payer_name: f.payer_name?.trim() || null,
        source_evidence: f.source_evidence?.trim() || null,
        declared_source_evidence: f.declared_source_evidence?.trim() || null,
        declared_date: f.declared_date,
        date_relation_note: f.date_relation_note?.trim() || null,
      })
      ElMessage.success('已核实订正')
    } else {
      await createPaymentRegistration({
        tax_type: f.tax_type,
        tax_period: f.tax_period.trim(),
        amount: f.amount,
        declared_amount: f.declared_amount,
        tax_office_query_date: f.tax_office_query_date,
        personal_payment_date: f.personal_payment_date,
        payer_name: f.payer_name || null,
        source_evidence: f.source_evidence || '',
        declared_source_evidence: f.declared_source_evidence || '',
        declared_date: f.declared_date,
      })
      ElMessage.success('已登记（登记≠过账，未核实字段已标待核）')
    }
    dialogVisible.value = false
    await refresh()
  } catch (e) { handleError(e, { defaultMsg: '保存缴款登记失败' }) }
  finally { saving.value = false }
}

defineExpose({ unmatchedCount })
</script>

<style scoped>
.from-guide { display: flex; align-items: center; gap: 8px; margin: 0 0 10px; color: var(--text-regular); font-size: 13px; }
.register-card { margin-bottom: 14px; }
.register-hint { color: var(--text-regular); font-size: 13px; line-height: 1.6; margin: 0 0 10px; }
.register-filter { color: var(--el-color-primary); font-size: 13px; margin: 0 0 10px; display: flex; align-items: center; gap: 8px; }
.register-pending { color: var(--el-color-warning-dark-2); }
.register-tag { margin-right: 4px; }
</style>
