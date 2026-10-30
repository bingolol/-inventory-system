<template>
  <section class="tax-evidence" aria-label="历史税务证据">
    <p>记录已取得的历史申报和缴款资料，供以后核对。保存只留存证据，不会生成凭证、改变申报状态或向税务局提交。</p>
    <div class="actions">
      <el-button type="primary" @click="newRecord">添加证据</el-button>
      <el-button @click="load">刷新</el-button>
    </div>
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon />
    <el-form v-if="editing" label-position="top" class="evidence-form" @submit.prevent="save">
      <h3>{{ form.supersedes_id ? `更正记录 ${form.supersedes_id}` : '添加历史税务证据' }}</h3>
      <p v-if="form.supersedes_id">更正会保留原记录及原因，不能覆盖或删除原资料。</p>
      <div class="fields">
        <el-form-item label="记录类型">
          <el-select v-model="form.record_type" aria-label="记录类型"><el-option label="缴款记录" value="payment" /><el-option label="申报记录" value="declaration" /></el-select>
        </el-form-item>
        <el-form-item label="税种或费用名称（必填）"><el-input v-model="form.tax_name" maxlength="100" aria-label="税种或费用名称" /></el-form-item>
        <el-form-item label="款项性质"><el-select v-model="form.payment_nature" aria-label="款项性质"><el-option label="待核" value="unknown" /><el-option label="正税" value="tax" /><el-option label="滞纳金" value="late_fee" /><el-option label="其他" value="other" /></el-select></el-form-item>
        <el-form-item label="所属期开始"><el-date-picker v-model="form.period_start" type="date" value-format="YYYY-MM-DD" aria-label="所属期开始" /></el-form-item>
        <el-form-item label="所属期结束"><el-date-picker v-model="form.period_end" type="date" value-format="YYYY-MM-DD" aria-label="所属期结束" /></el-form-item>
        <el-form-item label="原始金额（元）"><el-input v-model="form.amount" placeholder="不清楚可留空" aria-label="原始金额" /></el-form-item>
        <el-form-item label="页面所示日期"><el-date-picker v-model="form.reported_date" type="date" value-format="YYYY-MM-DD" aria-label="页面所示日期" /></el-form-item>
        <el-form-item label="付款人所述日期"><el-date-picker v-model="form.payer_date" type="date" value-format="YYYY-MM-DD" aria-label="付款人所述日期" /></el-form-item>
        <el-form-item label="付款人"><el-input v-model="form.payer_name" placeholder="不清楚可留空" aria-label="付款人" /></el-form-item>
        <el-form-item label="付款人依据"><el-input v-model="form.payer_basis" placeholder="如：本人说明，凭证待核" aria-label="付款人依据" /></el-form-item>
        <el-form-item label="原始资料位置（必填）"><el-input v-model="form.source_reference" maxlength="2000" placeholder="文件名或截图名称" aria-label="原始资料位置" /></el-form-item>
        <el-form-item label="资料中的位置（必填）"><el-input v-model="form.source_position" maxlength="70" placeholder="如：第 1 页第 3 行" aria-label="资料中的位置" /></el-form-item>
        <el-form-item label="核对状态"><el-select v-model="form.verification_status" aria-label="核对状态"><el-option label="待核" value="pending" /><el-option label="已核对" value="verified" /></el-select></el-form-item>
      </div>
      <el-form-item :label="form.supersedes_id ? '更正原因（必填）' : '说明或存在的差异'"><el-input v-model="form.notes" type="textarea" :rows="2" aria-label="说明或更正原因" /></el-form-item>
      <el-alert v-if="formError" :title="formError" type="error" :closable="false" />
      <el-button type="primary" native-type="submit" :loading="saving">保存证据</el-button>
      <el-button @click="editing = false">取消</el-button>
    </el-form>
    <p v-if="!loading && !error && !rows.length">暂无历史税务证据，可先添加申报或缴款资料。</p>
    <el-table v-else-if="!error" v-loading="loading" :data="rows" stripe aria-label="历史税务证据列表">
      <el-table-column label="类型" width="90"><template #default="{ row }">{{ row.record_type === 'payment' ? '缴款' : '申报' }}</template></el-table-column>
      <el-table-column prop="tax_name" label="税种或费用" min-width="130" />
      <el-table-column label="所属期" min-width="190"><template #default="{ row }">{{ row.period_start ? `${row.period_start} 至 ${row.period_end}` : '待核' }}</template></el-table-column>
      <el-table-column label="金额" width="110"><template #default="{ row }">{{ row.amount ?? '待核' }}</template></el-table-column>
      <el-table-column label="页面日期 / 付款人所述" min-width="190"><template #default="{ row }">{{ row.reported_date || '待核' }} / {{ row.payer_date || '待核' }}</template></el-table-column>
      <el-table-column label="来源及依据" min-width="220"><template #default="{ row }"><div>{{ row.source_reference }}{{ row.source_position ? `（${row.source_position}）` : '' }}</div><div>{{ row.payer_name || '付款人待核' }}{{ row.payer_basis ? `：${row.payer_basis}` : '' }}</div><div v-if="row.notes">{{ row.notes }}</div></template></el-table-column>
      <el-table-column label="状态" width="110"><template #default="{ row }">{{ row.verification_status === 'verified' ? '已核对' : '待核' }}<span v-if="row.supersedes_id">（更正）</span></template></el-table-column>
      <el-table-column label="操作" width="100"><template #default="{ row }"><el-button link type="primary" @click="correct(row)">更正</el-button></template></el-table-column>
    </el-table>
    <el-pagination v-if="total > pageSize" layout="prev, pager, next" :total="total" :page-size="pageSize" v-model:current-page="page" @current-change="load" />
  </section>
</template>

<script setup>
import { reactive, ref, watch } from 'vue'
import taxEvidenceApi from '../api/historicalTaxEvidence'
import { useAccountStore } from '../stores/account'

const store = useAccountStore()
const rows = ref([]), total = ref(0), page = ref(1), pageSize = 50
const editing = ref(false), saving = ref(false), loading = ref(false), error = ref(''), formError = ref('')
let generation = 0
const blank = () => ({ record_type: 'payment', tax_name: '', payment_nature: 'unknown', period_start: '', period_end: '', amount: '', reported_date: '', payer_date: '', payer_name: '', payer_basis: '', source_reference: '', source_position: '', verification_status: 'pending', notes: '', supersedes_id: null })
const form = reactive(blank())
function newRecord() { Object.assign(form, blank()); formError.value = ''; editing.value = true }
function correct(row) {
  const next = blank()
  for (const key of Object.keys(next)) if (key in row && key !== 'supersedes_id') next[key] = row[key] ?? ''
  Object.assign(form, next, { notes: '', supersedes_id: row.id })
  formError.value = ''; editing.value = true
}
async function load() {
  const account = store.currentAccountId, run = ++generation
  rows.value = []; total.value = 0; error.value = ''; loading.value = true
  if (!account) { loading.value = false; return }
  try {
    const result = await taxEvidenceApi.getHistoricalTaxEvidence({ skip: (page.value - 1) * pageSize, limit: pageSize }, { _boundAccountId: account })
    if (run === generation && account === store.currentAccountId) { rows.value = result.items; total.value = result.total }
  } catch {
    if (run === generation && account === store.currentAccountId) error.value = '证据记录读取失败，请检查连接后重试。'
  } finally { if (run === generation) loading.value = false }
}
async function save() {
  const account = store.currentAccountId
  formError.value = ''
  if (!account || !form.tax_name.trim() || !form.source_reference.trim() || !form.source_position.trim()) { formError.value = '请填写税种、原始资料位置及资料中的位置。'; return }
  if (Boolean(form.period_start) !== Boolean(form.period_end)) { formError.value = '所属期起止日期请同时填写；不清楚可都留空。'; return }
  if (form.payer_name && !form.payer_basis.trim()) { formError.value = '请填写付款人依据。'; return }
  if (form.supersedes_id && !form.notes.trim()) { formError.value = '请填写更正原因。'; return }
  const payload = { ...form }
  for (const key of ['period_start', 'period_end', 'amount', 'reported_date', 'payer_date', 'payer_name']) if (payload[key] === '') payload[key] = null
  saving.value = true
  try {
    await taxEvidenceApi.recordHistoricalTaxEvidence(payload, { _boundAccountId: account })
    if (account === store.currentAccountId) { editing.value = false; page.value = 1; await load() }
  } catch (err) {
    if (account === store.currentAccountId) formError.value = err.response?.data?.error?.message || '保存失败，请核对资料后重试。'
  } finally { saving.value = false }
}
watch(() => store.currentAccountId, () => { editing.value = false; Object.assign(form, blank()); page.value = 1; load() }, { immediate: true })
</script>

<style scoped>
.tax-evidence > p { max-width: 75ch; line-height: 1.6; }
.actions { display: flex; gap: 8px; margin: 16px 0; }
.evidence-form { margin: 16px 0 24px; padding: 16px; border: 1px solid var(--el-border-color); border-radius: 6px; }
.evidence-form h3 { margin-top: 0; }
.fields { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 0 16px; }
.fields :deep(.el-select), .fields :deep(.el-date-editor) { width: 100%; }
.el-pagination { margin-top: 16px; }
</style>
