<template>
  <section v-loading="loading" aria-label="业务确认" class="business-confirmation">
    <p>保存事实不会入账。请独立确认实际交付、用途和收付款；软件与助手共用这些内容。</p>
    <p>当前资料：{{ intake.original_filename || intake.invoice_no || `#${intake.id}` }}</p>
    <div v-if="loadError" role="alert"><p>{{ loadError }}</p><el-button @click="load">重新读取</el-button></div>
    <template v-else-if="record">
      <p role="status" aria-live="polite"><strong>{{ statusText }}</strong>（确认版本 {{ record.revision }}）</p>
      <p v-if="record.missing_fields.length">待确认：{{ record.missing_fields.map(key => record.field_labels[key]).join('、') }}</p>
      <p v-if="suggestionApplied" class="business-suggestion">已按票面与提取候选预填建议值，请逐项核对、修正后保存确认；实际交付日期与结算方式请自行填写。</p>
      <p v-if="record.last_error" role="alert" class="business-error">未完成：{{ record.last_error.message }}。修正事实后请重新预演。</p>
      <div v-if="desktopVisuals && !locked && !resultUnknown" class="business-step" data-testid="intake-next-action">
        <strong>{{ nextAction.title }}</strong>
        <p>{{ nextAction.hint }}</p>
      </div>
      <el-form label-position="top" :disabled="loading || Boolean(busy) || locked" class="business-form">
        <template v-for="field in fields" :key="field.key">
          <fieldset v-if="field.key === 'items'" class="business-items">
            <legend>产品明细（含税单价与票面税额）</legend>
            <div v-for="(item, index) in form.items" :key="index" class="business-item">
              <el-form-item :label="`产品${index + 1}`" :for="`business-product-${index}`">
                <el-select :id="`business-product-${index}`" v-model="item.product_id" filterable placeholder="请选择产品">
                  <el-option v-for="p in products" :key="p.id" :label="p.name" :value="p.id" />
                </el-select>
              </el-form-item>
              <el-form-item label="数量" :for="`business-quantity-${index}`"><el-input :id="`business-quantity-${index}`" v-model="item.quantity" inputmode="numeric" /></el-form-item>
              <el-form-item label="含税单价" :for="`business-price-${index}`"><el-input :id="`business-price-${index}`" v-model="item.unit_price" inputmode="decimal" placeholder="与票面一致，如1130表示含税1130元" /></el-form-item>
              <el-form-item label="税率" :for="`business-tax-${index}`"><el-input :id="`business-tax-${index}`" v-model="item.tax_rate" placeholder="例如0.13表示13%" inputmode="decimal" /></el-form-item>
              <el-form-item label="票面税额" :for="`business-line-tax-${index}`"><el-input :id="`business-line-tax-${index}`" v-model="item.tax_amount" inputmode="decimal" placeholder="多行含税票必填；单行可留空" /></el-form-item>
              <el-button :aria-label="`移除产品${index + 1}`" @click="form.items.splice(index, 1)">移除</el-button>
            </div>
            <el-button @click="form.items.push({ product_id: null, quantity: '', unit_price: '', tax_rate: '', tax_amount: '' })">添加产品明细</el-button>
          </fieldset>
          <el-form-item v-else :label="record.field_labels[field.key]" :for="`business-${field.key}`">
            <el-select v-if="field.options" :id="`business-${field.key}`" v-model="form[field.key]" clearable filterable placeholder="尚未确认">
              <el-option v-for="opt in field.options" :key="String(opt.value)" :label="opt.label" :value="opt.value" />
            </el-select>
            <el-input v-else :id="`business-${field.key}`" v-model="form[field.key]" :type="field.type || 'text'" :placeholder="field.placeholder || '按实际情况确认'" />
          </el-form-item>
        </template>
      </el-form>
      <div class="business-actions">
        <el-button :disabled="loading || Boolean(busy)" @click="load">重新读取</el-button>
        <el-button :disabled="loading || locked || Boolean(busy)" :loading="busy === 'save'" @click="save">保存确认事实</el-button>
        <el-button :disabled="loading || locked || Boolean(busy) || dirty || record.missing_fields.length > 0" :loading="busy === 'preview'" @click="preview">查看入账预演</el-button>
        <span v-if="dirty">表单有修改，请先保存。</span>
      </div>
      <section v-if="record.preview || record.result" aria-label="入账影响" class="business-impact">
        <h3>{{ record.status === 'executed' ? '实际入账结果' : record.status === 'previewed' ? '入账预演' : '上次预演（已失效）' }}</h3>
        <p v-if="record.status !== 'executed'">预演不会生成正式记录。请核对实际日期、科目和金额后再执行。</p>
        <p>业务日期：{{ impact.business_date }}；票面日期：{{ impact.invoice_date || '无发票' }}</p>
        <div v-for="(voucher, index) in impact.vouchers" :key="index" class="business-voucher">
          <p>{{ voucher.date }} <span v-if="voucher.id">凭证编号 #{{ voucher.id }}（{{ voucher.name }}）</span><span v-else>拟生成凭证 {{ index + 1 }}</span></p>
          <table><thead><tr><th>科目</th><th>借方（元）</th><th>贷方（元）</th></tr></thead>
            <tbody><tr v-for="(line, lineIndex) in voucher.lines" :key="lineIndex"><td>{{ accountName(line.account_code) }}</td><td>{{ line.debit }}</td><td>{{ line.credit }}</td></tr></tbody>
          </table>
        </div>
        <p v-for="item in impact.inventory_changes" :key="item.product_id">{{ productName(item.product_id) }}：库存变动 {{ item.quantity }}，金额 {{ item.value }} 元</p>
        <p v-if="record.result">{{ enums.getLabel('source_ref_types', record.result.business_type) }} #{{ record.result.business_id }}<span v-if="record.result.invoice_id">；发票 #{{ record.result.invoice_id }}</span><span v-if="record.result.personal_advance_id">；个人垫付单 #{{ record.result.personal_advance_id }}</span></p>
      </section>
      <el-alert v-if="resultUnknown" type="warning" :closable="false" show-icon role="alert"
                class="business-result-unknown" data-testid="result-unknown">
        <template #title>结果待核对：请求没有拿到结论，可能已入账，也可能没有。</template>
        <p>请先点「重新读取」查看这笔资料当前状态；显示「已入账」时不要再提交，显示「待执行」时可重新执行。</p>
        <el-button size="small" @click="load">重新读取</el-button>
      </el-alert>
      <el-button type="primary" :disabled="!canExecute" :loading="busy === 'execute'" @click="execute">确认执行入账</el-button>
    </template>
  </section>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import intakeApi from '../api/intake'
import partnerApi from '../api/partners'
import productApi from '../api/products'
import bankApi from '../api/bankAccounts'
import {createLedgerScope} from '../utils/ledgerScope'
import { useEnumsStore } from '../stores/enums'
import { handleError } from '../api/index'
import { isResultUnknown } from '../utils/errorHandler'
import { useDesktopVisuals } from '../composables/useDesktopVisuals'
import { readAllPages } from '../composables/readAllPages'

const desktopVisuals = useDesktopVisuals()

const props = defineProps({ intake: { type: Object, required: true } })
const emit = defineEmits(['changed'])
const enums = useEnumsStore()
const record = ref(null), form = reactive({ items: [] })
const loading = ref(true), busy = ref(''), loadError = ref(''), initial = ref('')
// 执行入账请求已发出但没拿到业务结论（断网/超时/5xx）：显式「结果待核对」状态
const resultUnknown = ref(false)
const products = ref([]), suppliers = ref([]), customers = ref([]), banks = ref([])
let active=true
const authority=createLedgerScope(),original=authority.capture(),intakeIdAtOpen=props.intake.id
const same=()=>active&&original.verified&&authority.same(original)&&props.intake.id===intakeIdAtOpen
watch(authority.key,()=>{record.value=null;for(const key of Object.keys(form))delete form[key];form.items=[];products.value=[];suppliers.value=[];customers.value=[];banks.value=[];loadError.value='账本或授权已变化，请回收件箱重新选择原件。'},{flush:'sync'})
onBeforeUnmount(() => { active = false })
const options = (entries) => entries.map(([value, label]) => ({ value, label }))
// Business names and contextual purpose labels come from /api/enums.
const purposeOptions = computed(() => {
  if (form.business_kind === 'purchase') return enums.purchasePurposeOptions
  const values = enums.getValues('intake_purpose_by_business_kind')[form.business_kind] || []
  return values.map(value => ({ value, label: enums.getLabel(`intake_${form.business_kind}_purpose`, value) }))
})
// 收付款方式按业务类型取合法组合（判据在 backend/enums.py，界面不抄规则）：
// 销售回款不能选个人垫付——个人代收客户货款不产生任何收款事实。
const settlementChoices = computed(() => enums.getValues('intake_settlement_by_business_kind')[form.business_kind] || [])
const settlementOptions = computed(() => settlementChoices.value.map(
  value => ({ value, label: enums.getLabel('intake_settlement', value) })))
watch(() => form.business_kind, () => {
  if (!settlementChoices.value.length) return   // 枚举没加载好时不动用户已确认的事实
  if (form.settlement && !settlementChoices.value.includes(form.settlement)) form.settlement = ''
})
const fields = computed(() => {
  const result = [
    { key: 'business_kind', options: enums.getValues('intake_business_kind').map(value => ({ value, label: enums.getLabel('intake_business_kind', value) })) },
    { key: 'purpose', options: purposeOptions.value }, { key: 'actual_date', type: 'date' },
    { key: 'delivery_completed', options: options([[true, '已完成'], [false, '尚未完成']]) },
    { key: 'amount_with_tax' }, { key: 'tax_amount' },
  ]
  if (form.business_kind && form.business_kind !== 'expense') result.push({ key: 'partner_id', options:
    (form.business_kind === 'sale' ? customers.value : suppliers.value).map(item => ({ value: item.id, label: item.name })) })
  if (['purchase', 'sale'].includes(form.business_kind)) result.push({ key: 'items' })
  if (form.business_kind === 'expense') result.push(
    { key: 'has_invoice', options: options([[true, '已取得发票'], [false, '未取得发票']]) },
    { key: 'expense_category', options: enums.expenseCategoryOptions.filter(item => !enums.getValues('intake_excluded_expense_categories').includes(item.value)) },
    { key: 'functional_category', options: enums.expenseFunctionCategoryOptions },
  )
  if (['purchase', 'fixed_asset'].includes(form.business_kind) || (form.business_kind === 'expense' && form.has_invoice === true)) {
    result.push({ key: 'input_tax_deducted', options: options([[false, '尚未抵扣'], [true, '已实际抵扣']]) })
    if (form.input_tax_deducted === true) result.push({ key: 'input_tax_deduction_date', type: 'date' })
  }
  if (form.business_kind === 'fixed_asset') result.push({ key: 'asset_code' }, { key: 'asset_name' },
    { key: 'asset_start_date', type: 'date' }, { key: 'useful_life' }, { key: 'salvage_rate', placeholder: '例如0.05表示5%' })
  result.push({ key: 'settlement', options: settlementOptions.value })
  if (['company', 'personal'].includes(form.settlement)) {
    result.push({ key: 'settlement_date', type: 'date' }, { key: 'settlement_amount' })
    result.push(form.settlement === 'company'
      ? { key: 'bank_account_id', options: banks.value.map(item => ({ value: item.id, label: `${item.bank_name} ${item.account_number}` })) }
      : { key: 'advancer_name' })
  }
  result.push({ key: 'description' })
  return result
})
const locked = computed(() => !same()||!original.writable||props.intake.status !== 'pending' || record.value?.status === 'executed')
function changes() {
  const result = Object.fromEntries(fields.value.map(({ key }) => [key, form[key] === '' || form[key] == null ? null : form[key]]))
  if (Array.isArray(result.items)) {
    result.items = result.items.map(item => ({
      ...item,
      tax_amount: item.tax_amount === '' || item.tax_amount == null ? null : item.tax_amount,
    }))
  }
  return result
}
const dirty = computed(() => JSON.stringify(changes()) !== initial.value)
const canExecute = computed(() => active && !loading.value && !loadError.value && !locked.value && !busy.value && !dirty.value && record.value?.status === 'previewed' && Boolean(record.value.preview_token))
const nextAction = computed(() => {
  if (loading.value || busy.value) return { title: '正在读取或处理资料', hint: '状态返回后再继续，避免重复操作。' }
  if (dirty.value || record.value?.missing_fields.length) {
    return { title: '下一步：核对并保存事实', hint: '补齐上方待确认的内容，保存后才能查看预演。' }
  }
  if (canExecute.value) {
    return { title: '下一步：核对预演并确认执行入账', hint: '核对日期、库存变动、往来款和凭证金额；最后仍需确认。' }
  }
  return { title: '下一步：查看入账预演', hint: '先看准备生成的记录和凭证，没有确认执行就不会入账。' }
})

const impact = computed(() => record.value?.result || record.value?.preview)
const statusText = computed(() => {
  if (props.intake.status === 'linked') return '已关联已有发票，请核对原业务记录'
  if (!record.value?.revision) return props.intake.status === 'posted' ? '已有入账记录，请核对关联发票' : '尚未确认业务事实'
  return enums.getLabel('intake_business_status', record.value.status) || '状态待核对'
})
const accountNames = { '1002': '银行存款', '1122': '应收账款', '1403': '原材料', '1405': '库存商品', '1601': '固定资产', '2202': '应付账款', '2241': '其他应付款', '222101': '增值税销项税额', '222102': '增值税进项税额', '222103': '应交增值税', '6001': '主营业务收入', '6401': '主营业务成本', '6601': '管理费用', '6602': '销售费用', '6603': '财务费用' }
function accountName(code) { return `${accountNames[code] || '其他科目'}（${code}）` }
function productName(id) { return products.value.find(item => item.id === id)?.name || `产品 #${id}` }
function checkedBusiness(data) {
  if(!data || data.intake_id!==intakeIdAtOpen || !Number.isSafeInteger(data.revision) || data.revision<0 ||
    !data.facts || typeof data.facts!=='object' || Array.isArray(data.facts) ||
    (data.facts.items!=null&&!Array.isArray(data.facts.items)) || !Array.isArray(data.history) ||
    !Array.isArray(data.missing_fields) || !data.field_labels || typeof data.field_labels!=='object' ||
    typeof data.status!=='string' || !data.status)
    throw new Error('收件业务原件、版本或事实不匹配，请重新读取')
  return data
}
async function readIntakeBusiness(id,scope) {
  const data=await intakeApi.getBusiness(id,scope)
  return checkedBusiness(data)
}
function apply(data) {
  checkedBusiness(data)
  // 拿到服务器最新记录后业务结论已明确，撤销「结果待核对」警示
  resultUnknown.value = false
  record.value = data
  for (const key of Object.keys(form)) delete form[key]
  Object.assign(form, structuredClone(data.facts), { items: structuredClone(data.facts.items || []) })
  initial.value = JSON.stringify(changes())
}

// 票面建议预填：仅填已保存事实中为空的字段，用户核对后保存才生效；
// 实际交付日期、交付完成、结算方式等需人工确认的事实不预填。
const suggestionApplied = ref(false)

function applySuggestions() {
  const intake = props.intake || {}
  const fill = (key, value) => {
    if (value === null || value === undefined || value === '') return
    if (form[key] === null || form[key] === undefined || form[key] === '') {
      form[key] = value
      suggestionApplied.value = true
    }
  }
  if (intake.direction === 'out') fill('business_kind', 'sale')
  else if (intake.direction === 'in') fill('business_kind', 'purchase')
  fill('amount_with_tax', intake.amount_with_tax === null || intake.amount_with_tax === undefined ? '' : Number(intake.amount_with_tax))
  fill('tax_amount', intake.tax_amount === null || intake.tax_amount === undefined ? '' : Number(intake.tax_amount))
  const name = (intake.counterparty_name || '').trim()
  if (form.business_kind && form.business_kind !== 'expense' && name) {
    const list = form.business_kind === 'sale' ? customers.value : suppliers.value
    const hits = list.filter(item => item.name === name)
    if (hits.length === 1) fill('partner_id', hits[0].id)
  }
  const candidates = intake.extraction?.items || []
  if (['purchase', 'sale'].includes(form.business_kind) && candidates.length && !form.items.length) {
    form.items = candidates.map(item => {
      const quantity = Number(item.quantity) || 0
      const gross = (Number(item.amount_without_tax) || 0) + (Number(item.tax_amount) || 0)
      return { product_id: null, quantity,
        unit_price: quantity ? Math.round(gross / quantity * 100) / 100 : '',
        tax_rate: Number(item.tax_rate) || 0,
        tax_amount: item.tax_amount === null || item.tax_amount === undefined || item.tax_amount === ''
          ? '' : Number(item.tax_amount) }
    })
    suggestionApplied.value = true
  }
}
let loadVersion = 0
async function load() {
  const version = ++loadVersion
  const intakeId = props.intake.id
  const isCurrent=()=>same()&&version===loadVersion
  if(!isCurrent()){loading.value=false;loadError.value='原件授权尚未核实';return}
  loading.value = true
  loadError.value = ''
  try {
    const [data, ps, ss, cs, bs] = await Promise.all([readIntakeBusiness(intakeId,original.api),
      readAllPages(params=>productApi.getProducts(params,original.api),{},isCurrent),
      readAllPages(params=>partnerApi.getSuppliers(params,original.api),{},isCurrent),
      readAllPages(params=>partnerApi.getCustomers(params,original.api),{},isCurrent), bankApi.getBankAccounts(original.api)])
    if (!isCurrent()) return
    if(!Array.isArray(ps)||!Array.isArray(ss)||!Array.isArray(cs)||!Array.isArray(bs.items||bs))throw Error('基础资料尚未核实')
    products.value = ps; suppliers.value = ss; customers.value = cs; banks.value = bs.items || bs
    apply(data)
    applySuggestions()
  } catch (error) {
    if (!isCurrent()) return
    loadError.value = '读取确认事实或基础资料失败，请重新读取后继续。'
    handleError(error, { defaultMsg: loadError.value })
  } finally { if (isCurrent()) loading.value = false }
}
async function perform(action, request, { onResultUnknown } = {}) {
  if(!same()||!original.writable||busy.value)return
  busy.value=action
  try {
    const data = await request()
    if(!same())return
    if(action==='execute'){
      try{const actual=await readIntakeBusiness(intakeIdAtOpen,original.api);if(!same())return;apply(actual);if(actual.status!=='executed')resultUnknown.value=true}catch{if(same())resultUnknown.value=true}
    }else apply(data)
    if(same())emit('changed')
    if (data.status === 'failed') ElMessage.error(data.last_error?.message || '未完成，请核对原因')
  } catch (error) {
    // 入账不可逆，重复提交会产生第二张凭证：请求没拿到业务结论时不能当失败诱导重试，
    // 改为显式「结果待核对」状态，把判断权交回用户（先重新读取核对，再决定是否重新执行）
    if(!same())return
    if (onResultUnknown && isResultUnknown(error)) onResultUnknown()
    else handleError(error, { defaultMsg: '操作未完成，请重新读取并核对后再继续' })
  }
  finally { busy.value = '' }
}
function lineTaxError() {
  if (!['purchase', 'sale'].includes(form.business_kind) || !Array.isArray(form.items) || form.items.length <= 1) return ''
  if (!Number(form.tax_amount)) return ''
  const index = form.items.findIndex(item => item.tax_amount === '' || item.tax_amount === null || item.tax_amount === undefined)
  return index >= 0 ? `第 ${index + 1} 行缺少票面税额；多行含税票必须逐行填写，单行票可用整票税额。` : ''
}
function save() { return perform('save', () => intakeApi.saveBusinessFacts(props.intake.id, { expected_revision: record.value.revision, changes:changes()},original.api)) }
function preview() {
  const error = lineTaxError()
  if (error) { ElMessage.error(error); return }
  return perform('preview', () => intakeApi.previewBusiness(props.intake.id,original.api))
}
async function execute() {
  if (!canExecute.value) return
  const token = record.value.preview_token
  try {
    await ElMessageBox.confirm([
      '点「确认入账」，这张单会正式入账。',
      '请先核对：业务日期、库存变动、往来款、凭证金额。',
      '发现不符，点「返回核对」，不会入账。',
    ].join('\n'), '执行当前预演', {
      confirmButtonText: '确认入账', cancelButtonText: '返回核对', type: 'warning',
    })
  } catch { return }
  if (!same()||!original.writable||!canExecute.value || record.value.preview_token !== token) return
  // 新一轮请求发出前撤销上一轮的「结果待核对」：只有拿到新结论才恢复该状态
  resultUnknown.value = false
  await perform('execute', () => intakeApi.executeBusiness(props.intake.id,token,original.api), {
    onResultUnknown: () => { resultUnknown.value = true },
  })
}
onMounted(load)
</script>

<style scoped>
.business-confirmation { color: var(--el-text-color-primary); line-height: 1.6; }
.business-form { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 0 20px; }
.business-form :deep(.el-select) { width: 100%; }
.business-items { grid-column: 1 / -1; min-width: 0; margin: 0 0 20px; padding: 12px; border: 1px solid var(--el-border-color); }
.business-item { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; }
.business-item .el-form-item { flex: 1 1 110px; }
.business-actions { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; margin: 16px 0; }
.business-result-unknown { margin: 0 0 16px; }
.business-actions .el-button + .el-button { margin-left: 0; }
.business-impact { margin: 24px 0; overflow-x: auto; }
.business-voucher table { border-collapse: collapse; width: 100%; margin-bottom: 20px; }
.business-voucher th, .business-voucher td { padding: 8px; text-align: right; border-bottom: 1px solid var(--el-border-color); }
.business-voucher th:first-child, .business-voucher td:first-child { text-align: left; }
.business-error { color: var(--el-text-color-primary); border-left: 3px solid var(--el-color-danger); padding-left: 12px; }
.business-suggestion { color: var(--el-text-color-secondary); border-left: 3px solid var(--el-color-primary); padding-left: 12px; }
@media (max-width: 700px) { .business-form { grid-template-columns: 1fr; } }
 .business-step {
   margin-block: var(--spacing-2) var(--spacing-3);
   padding: var(--spacing-2) var(--spacing-3);
   color: var(--text-primary);
   background: var(--primary-lighter);
   border-inline-start: var(--spacing-1) solid var(--action-fill);
 }
 .business-step p { margin: var(--spacing-1) 0 0; color: var(--text-secondary); }
</style>
