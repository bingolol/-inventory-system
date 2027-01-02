<template>
  <div>
    <el-card shadow="never">
      <template #header>
        <div class="card-header">
          <span class="page-title">{{ title }}</span>
          <div>
            <el-button type="primary" @click="showCreate"><el-icon><Plus /></el-icon> {{ addLabel }}</el-button>
            <el-button type="warning" plain style="margin-left:8px" @click="showNoInvoiceCreate">
              <el-icon><Document /></el-icon> {{ noInvoiceLabel }}
            </el-button>
            <el-button plain size="small" @click="openReturns(null)">退货原次核对</el-button>
            <el-dropdown style="margin-left:8px">
              <el-button><el-icon><Download /></el-icon> 导出</el-button>
              <template #dropdown>
                <el-dropdown-menu>
                  <el-dropdown-item @click="exportData('excel')">Excel</el-dropdown-item>
                  <el-dropdown-item @click="exportData('csv')">CSV</el-dropdown-item>
                </el-dropdown-menu>
              </template>
            </el-dropdown>
          </div>
        </div>
      </template>
      <FilterBar class="order-list-toolbar"
        :hint="showKeywordSearch ? '可按单号、供应商或项目查找；展开对应行核对商品、单价和凭据。单据状态与付款状态分别显示。' : '按日期和状态查找；展开对应行核对商品、单价和凭据。'"
        @search="search" @reset="resetFilters">
        <el-input v-if="showKeywordSearch" v-model="keyword" placeholder="搜索单号/供应商/项目" clearable style="width:220px" @clear="search" @keyup.enter="search">
          <template #prefix><el-icon><Search /></el-icon></template>
        </el-input>
        <el-date-picker v-model="dateRange" type="daterange" range-separator="至" start-placeholder="开始日期" end-placeholder="结束日期" value-format="YYYY-MM-DD" @change="search" />
        <el-select v-model="statusFilter" placeholder="状态筛选" clearable style="width:120px" @change="search">
          <el-option v-for="opt in enumsStore.orderStatusOptions" :key="opt.value" :label="opt.label" :value="opt.value" />
        </el-select>
      </FilterBar>
      <p v-if="compactDesktopOrders && list.length" class="order-scroll-hint">横向滚动可查看后续列和操作</p>
      <el-table class="order-list-table" :data="list" stripe style="width:100%" v-loading="loading" show-summary :summary-method="getSummaries" :row-class-name="orderRowClass" :scrollbar-always-on="compactDesktopOrders">
        <template #empty>
          <ReadFeedback :status="status" empty :data-testid="status === RESOURCE_ERROR ? 'list-error' : undefined"
            :error-text="'列表读取失败，不能当作没有' + emptyLabel" :empty-text="'暂无' + emptyLabel" @retry="loadData" />
        </template>
        <el-table-column type="expand" width="40">
          <template #default="{ row }">
            <div style="padding:8px 24px">
              <div v-if="row.evidence" class="evidence-line">凭据说明：{{ row.evidence }}</div>
              <el-table :data="row.items" size="small" :border="true" style="width:100%">
                <el-table-column prop="product_name" label="商品" min-width="120" />
                <el-table-column prop="quantity" label="数量" width="80" />
                <el-table-column v-if="orderType === 'sale' && row.source_type === 'no_invoice'" label="含税成交单价" width="130" align="right">
                  <template #default="{ row: item }">{{ item.gross_unit_price == null ? '未登记' : '¥' + item.gross_unit_price }}</template>
                </el-table-column>
                <el-table-column prop="unit_price" :label="orderType === 'sale' ? '不含税单价' : '单价'" width="110" align="right"><template #default="{ row: item }"><span class="money">¥{{ formatMoney(item.unit_price) }}</span></template></el-table-column>
                <el-table-column prop="total_price" :label="orderType === 'sale' ? '不含税小计' : '小计'" width="110" align="right"><template #default="{ row: item }"><span class="money">¥{{ formatMoney(item.total_price) }}</span></template></el-table-column>
              </el-table>
            </div>
          </template>
        </el-table-column>
        <el-table-column prop="order_no" label="单号" min-width="130">
          <template #default="{ row }">
            <div class="order-no">
              <div class="order-no-line1">{{ splitOrderNo(row.order_no).line1 }}</div>
              <div class="order-no-line2">{{ splitOrderNo(row.order_no).line2 }}</div>
            </div>
          </template>
        </el-table-column>
        <el-table-column v-if="!compactDesktopOrders" key="standard-partner-position" :prop="term.partnerPropName" :label="term.partnerLabel" min-width="120" />
        <el-table-column v-if="!compactDesktopOrders" key="standard-count-position" label="商品数" min-width="80"><template #default="{ row }">{{ row.items?.length || 0 }}</template></el-table-column>
        <el-table-column prop="total_price" label="总价" min-width="110" align="right"><template #default="{ row }"><span class="money">¥{{ formatMoney(row.total_price) }}</span></template></el-table-column>
        <!-- 宽屏鼠标端把原收付状态放在金额旁，不被右侧固定操作遮住。 -->
        <el-table-column v-if="paymentBesideTotal" key="desktop-payment-position" prop="payment_status" :label="term.paymentStatusLabel" min-width="100" align="center"><template #default="{ row }"><StatusTag :status="row.payment_status" type="payment_status" size="small" /></template></el-table-column>
        <el-table-column v-if="compactDesktopOrders" key="zoom-partner-position" :prop="term.partnerPropName" :label="term.partnerLabel" min-width="120" />
        <el-table-column v-if="compactDesktopOrders" key="zoom-count-position" label="商品数" min-width="80"><template #default="{ row }">{{ row.items?.length || 0 }}</template></el-table-column>
        <el-table-column prop="has_invoice" label="已开票" min-width="80" align="center"><template #default="{ row }"><span class="status-badge" :class="row.has_invoice?'success':'info'">{{ row.has_invoice?'是':'否' }}</span></template></el-table-column>
        <!-- 来源形态：这张单有没有票（source_type），与「已开票」（发票关联表）是两个概念 -->
        <el-table-column label="来源" min-width="80" align="center">
          <template #default="{ row }">
            <el-tooltip v-if="row.evidence" :content="'凭据说明：' + row.evidence" placement="top">
              <span class="status-badge" :class="sourceTypeBadgeClass(row.source_type)">{{ sourceTypeLabel(row.source_type) }}</span>
            </el-tooltip>
            <span v-else class="status-badge" :class="sourceTypeBadgeClass(row.source_type)">{{ sourceTypeLabel(row.source_type) }}</span>
          </template>
        </el-table-column>
        <el-table-column v-if="orderType==='purchase'" prop="payment_method" label="支付方式" min-width="100" align="center"><template #default="{ row }"><span class="status-badge" :class="row.payment_method==='company'?'primary':'warning'">{{ enumsStore.getLabel('payment_method', row.payment_method) }}</span></template></el-table-column>
        <!-- 扣除状态（#316）：无票采购按含税全额入成本、不产生进项税，恒不可抵扣；
             发票驱动采购能否抵扣由票种认证与身份段回答，后端不发值，这里只显示 — -->
        <el-table-column v-if="orderType==='purchase'" label="扣除状态" min-width="90" align="center">
          <template #default="{ row }">
            <span v-if="row.deduction_status" class="status-badge info">{{ enumsStore.getLabel('purchase_deduction_status', row.deduction_status) }}</span>
            <span v-else>—</span>
          </template>
        </el-table-column>
        <el-table-column v-if="!paymentBesideTotal" key="standard-payment-position" prop="payment_status" :label="term.paymentStatusLabel" min-width="100" align="center"><template #default="{ row }"><StatusTag :status="row.payment_status" type="payment_status" size="small" /></template></el-table-column>
        <el-table-column prop="status" label="状态" min-width="190">
          <template #default="{ row }">
            <StatusTag :status="row.status" type="order" size="small" :label="enumsStore.getLabel('order_status', row.status)" />
            <span v-if="row.status==='suspended'" class="suspended-hint">
              业务日期 {{ formatDate(row.business_date) }} 未到，届时确认生效
            </span>
          </template>
        </el-table-column>
        <el-table-column prop="business_date" :label="term.dateLabel" min-width="110"><template #default="{ row }">{{ formatDate(row.business_date) }}</template></el-table-column>
        <el-table-column prop="notes" label="备注" min-width="100" />
        <el-table-column label="附件" min-width="76" align="center">
          <template #default="{ row }">
            <RecordAttachmentButton :business-type="orderType" :record-id="row.id" />
          </template>
        </el-table-column>
        <el-table-column label="操作" width="200" :fixed="compactDesktopOrders ? false : 'right'">
          <template #default="{ row }">
            <el-button v-if="isDraft(row)" size="small" link type="primary" @click="showEdit(row)">编辑</el-button>
            <el-popconfirm v-if="row.status==='suspended' && props.api.confirmSuspension"
              :title="suspensionReview(row)" :width="308" popper-class="decision-review-popper"
              confirm-button-text="确认到期单" cancel-button-text="返回核对" @confirm="handleConfirmSuspension(row)">
              <template #reference><el-button size="small" link type="primary" style="margin-left:4px">到期确认</el-button></template>
            </el-popconfirm>
            <el-popconfirm v-if="isDraft(row)" title="确认入账后不能再修改，录错请删除后重新录入。"
              confirm-button-text="确认入账" cancel-button-text="保留草稿" @confirm="orderForm.completeDraft(row.id)">
              <template #reference><el-button size="small" link type="primary">确认入账</el-button></template>
            </el-popconfirm>
            <el-button v-if="row.status==='completed'" :disabled="!accountStore.currentLedgerWritable" size="small" link type="warning" @click="openReturns(row)">退货</el-button>
            <template v-for="ra in rowActions" :key="ra.label">
              <el-popconfirm v-if="row.status !== 'cancelled' && ra.condition(row) && ra.confirm" :title="ra.confirm" @confirm="ra.handler(row)">
                <template #reference><el-button size="small" link :type="ra.type||'primary'" style="margin-left:4px">{{ ra.label }}</el-button></template>
              </el-popconfirm>
              <el-button v-else-if="row.status !== 'cancelled' && ra.condition(row)" size="small" link :type="ra.type||'primary'" style="margin-left:4px" @click="ra.handler(row)">{{ ra.label }}</el-button>
            </template>
            <el-button v-if="row.status === 'suspended' || row.status === 'completed' || (row.status === 'pending' && row.can_edit === false)"
              size="small" link type="danger" @click="askDelete(row)">删除</el-button>
            <el-popconfirm v-else-if="isDraft(row)"
              :title="deletionReview(row)" :width="308" popper-class="decision-review-popper"
              confirm-button-text="删除此单" cancel-button-text="保留单据" @confirm="orderForm.deleteDraft(row.id)">
              <template #reference><el-button size="small" link type="danger" style="margin-left:4px">删除</el-button></template>
            </el-popconfirm>
          </template>
        </el-table-column>
      </el-table>
      <div class="pagination-bar">
        <el-pagination v-model:current-page="pagination.page.value" v-model:page-size="pagination.pageSize.value" :total="pagination.total.value" :page-sizes="[10,20,50,100]" layout="total, sizes, prev, pager, next" @current-change="loadData" @size-change="pagination.onSizeChange" />
      </div>
    </el-card>

    <el-dialog v-model="deleteVisible" :title="'删除' + term.orderLabel + '？'" width="min(440px, calc(100vw - 32px))"
      :close-on-click-modal="false" :close-on-press-escape="!deleting" :show-close="!deleting" destroy-on-close>
      <template v-if="deletingRow">
        <p>{{ deletingRow.order_no }}</p>
        <p v-if="deletingRow.status === 'suspended'">删除后，这张挂起单不再入账，保留原单供查询。</p>
        <p v-else>系统将撤销这张单的库存变动和记账凭证，保留原单供查询。删除后不能恢复，录错请重新录入。</p>
        <template v-if="deletingRow.payment_status !== 'unpaid'">
          <el-checkbox v-model="refunded" :disabled="deleting">关联{{ cashLabel }}已实际退回，同意一并冲销</el-checkbox>
          <p>款项尚未退回时请勿勾选。若未勾选且仍有有效{{ cashLabel }}，系统会阻止删除。</p>
        </template>
      </template>
      <template #footer>
        <el-button :disabled="deleting" @click="deleteVisible = false">保留单据</el-button>
        <el-button type="danger" :loading="deleting" @click="cancelOrder(deletingRow)">删除此单</el-button>
      </template>
    </el-dialog>

    <OrderFormDialog
      ref="createDialogRef"
      v-model:visible="orderForm.dialogVisible.value"
      :is-edit="false"
      v-model:draft-attachment="orderDraftAttachment"
      :form="orderForm.form.value"
      :products="products"
      :partners="partners"
      :order-total="orderForm.orderTotal.value"
      :on-product-change="orderForm.onItemProductChange"
      :operation-feedback="orderForm.operationFeedback.value"
      :order-type="orderType"
      :title-name="term.title"
      :partner-label="term.partnerLabel"
      :partner-field="term.partnerField"
      :partner-mode="term.partnerMode"
      :show-date="true"
      :show-tax-rate-on-edit="orderType!=='sale'"
      :show-stock="term.showStock"
      :show-custom-price="term.showCustomPrice"
      :show-payment-method="term.showPaymentMethod"
      :use-enums-for-payment="term.showPaymentMethod"
      :show-invoice-fields="true"
      :hide-payment-status="true"
      :business-type="term.businessType"
      :confirm-text="term.confirmText"
      @save="handleSave()"
      @save-and-new="handleSave(true)"
      @partner-change="onPartnerChange"
      @clear-feedback="orderForm.clearFeedback"
    />
    <ReturnOrderDialog v-model:visible="returnVisible" :order-type="orderType" :order-id="returnOrderId" @saved="loadData" />
    <NoInvoiceOrderDialog
      v-model:visible="noInvoiceDialogVisible"
      :order-type="orderType"
      :products="products"
      :partners="partners"
      @saved="onNoInvoiceSaved"
    />
    <OrderFormDialog
      v-model:visible="orderForm.editDialogVisible.value"
      :is-edit="true"
      :form="orderForm.editForm.value"
      :products="products"
      :partners="partners"
      :order-total="orderForm.editOrderTotal.value"
      :on-product-change="orderForm.onEditItemProductChange"
      :order-type="orderType"
      :title-name="term.title"
      :partner-label="term.partnerLabel"
      :partner-field="term.partnerField"
      :partner-mode="term.partnerMode"
      :show-date="false"
      :show-tax-rate-on-edit="orderType!=='sale'"
      :show-stock="term.showStock"
      :show-custom-price="term.showCustomPrice"
      :show-payment-method="term.showPaymentMethod"
      :use-enums-for-payment="term.showPaymentMethod"
      :hide-payment-status="orderType === 'sale' || term.showPaymentMethod"
      :business-type="term.businessType"
      @save="handleEditSave"
    />
  </div>
</template>

<script setup>
import { ref, computed, watch, onBeforeUnmount } from 'vue'
import { ElMessage } from 'element-plus'
import partnersApi from '../api/partners'
import ordersApi from '../api/orders'
import invoicesApi from '../api/invoices'
import { formatMoney, formatDate, splitOrderNo } from '../utils/format'
import { handleError } from '../api/index'
import RecordAttachmentButton from './RecordAttachmentButton.vue'
import {useAttachmentScope} from '../composables/useLedgerBoundBlob'
import {bindDraftAfterSave} from '../utils/draftAttachment'
import { buildSaleInvoicePayload, buildPurchaseInvoicePayload } from '../utils/saleInvoice'
import { keepHeaderClearItems } from '../utils/orderFormReset'
import { getTaxRate,setTaxRate,clearTaxRateMemory } from '../utils/taxRateMemory'
import { ensureCustomerId } from '../utils/partnerEnsure'
import StatusTag from './StatusTag.vue'
import OrderFormDialog from './OrderFormDialog.vue'
import NoInvoiceOrderDialog from './NoInvoiceOrderDialog.vue'
import ReturnOrderDialog from './ReturnOrderDialog.vue'
import FilterBar from './FilterBar.vue'
import ReadFeedback from './ReadFeedback.vue'
import { RESOURCE_ERROR } from '../composables/readResource'
import { useOrderPage } from '../composables/useOrderPage'
import { useAccountStore } from '../stores/account'
import {createLedgerScope} from '../utils/ledgerScope'
import { getOrderTerminology, buildOrderPayload } from '../constants/terminology'
import { saleEditPatch } from '../utils/saleEdit'
import { sourceTypeLabel, sourceTypeBadgeClass } from '../utils/noInvoiceOrder'

const props = defineProps({
  title: { type: String, required: true },
  orderType: { type: String, required: true },
  api: { type: Object, required: true },
  addLabel: { type: String, default: '新建' },
  confirmText: { type: String, default: '确认' },
  emptyLabel: { type: String, default: '记录' },
  titleName: { type: String, default: '' },
  partnerLabel: { type: String, default: '' },
  partnerMode: { type: String, default: 'select' },
  partnerField: { type: String, default: 'supplier_id' },
  partnerPropName: { type: String, default: 'supplier_name' },
  paymentStatusLabel: { type: String, default: '支付状态' },
  deleteConfirmText: { type: String, default: '确定删除？' },
  showKeywordSearch: { type: Boolean, default: false },
  defaultForm: { type: Object, default: () => ({}) },
  autoFillPrice: { type: Boolean, default: null },
  onReturn: { type: Function, default: null },
  onCustomAction: { type: Function, default: null },
  rowActions: { type: Array, default: () => [] },
  // 待办直达定位的单据 id（/supply-chain?order=<id> 由宿主透传），非 null 时定位高亮
  focusOrderId: { type: Number, default: null }
})

const isDraft = (row) => row.status === 'pending' && row.can_edit === true

const term = computed(() => getOrderTerminology(props.orderType))
function suspensionReview(row) {
  return [
    `${term.value.orderLabel}：${row.order_no}`,
    `业务日期：${formatDate(row.business_date)}。未到期不能确认。`,
    '确认后补记库存和凭证，只入账一次。',
  ].join('\n')
}
function deletionReview(row) {
  return [
    props.deleteConfirmText,
    `${term.value.orderLabel}：${row.order_no}`,
    '点「保留单据」退出，不做修改。',
  ].join('\n')
}
const desktopOrderMedia = window.matchMedia?.('(min-width: 1024px) and (hover: hover) and (pointer: fine)')
// 窄桌面正文不足以并排显示金额、付款状态和固定操作；把操作留在横向滚动末端。
const compactDesktopOrderMedia = window.matchMedia?.('(min-width: 761px) and (max-width: 1080px) and (hover: hover) and (pointer: fine)')
const desktopOrderScan = ref(Boolean(desktopOrderMedia?.matches))
const compactDesktopOrders = ref(Boolean(compactDesktopOrderMedia?.matches))
const paymentBesideTotal = computed(() => desktopOrderScan.value || compactDesktopOrders.value)
const syncDesktopOrderScan = ({ matches }) => { desktopOrderScan.value = matches }
const syncCompactDesktopOrders = ({ matches }) => { compactDesktopOrders.value = matches }
desktopOrderMedia?.addEventListener('change', syncDesktopOrderScan)
compactDesktopOrderMedia?.addEventListener('change', syncCompactDesktopOrders)
onBeforeUnmount(() => {
  desktopOrderMedia?.removeEventListener('change', syncDesktopOrderScan)
  compactDesktopOrderMedia?.removeEventListener('change', syncCompactDesktopOrders)
  editRequest++
})

const accountStore = useAccountStore()
const authority=createLedgerScope(),pageScope=authority.capture()
const authorityCurrent=snapshot=>snapshot?.verified&&snapshot.writable&&authority.same(snapshot)
let createBinding=null,editBinding=null,deleteBinding=null
let editRequest=0
const writing=ref(false)
const accountName = computed(() => accountStore.currentAccount?.name || '')
const noInvoiceLabel = computed(() => (props.orderType === 'sale' ? '新建无票销售' : '新建无票采购'))
const noInvoiceDialogVisible = ref(false)
const returnVisible=ref(false),returnOrderId=ref(null)
function openReturns(row){returnOrderId.value=row?.id??null;returnVisible.value=true}
const orderDraftAttachment=ref(null)
const attachmentScope=useAttachmentScope()
// GT-D09：表单字段级校验结果由弹窗暴露的 validate() 返回，失败不再进入提交
const createDialogRef = ref(null)

// 未来属期挂起单据：属期到达后手动确认转正。不自动生效——自动任务与手动确认并存
// 容易重复入账；状态机只允许 suspended→completed 一次，重复确认会被后端拒绝。
async function handleConfirmSuspension(row) {
  if(!authorityCurrent(pageScope)||writing.value)return
  writing.value=true
  try {
    await props.api.confirmSuspension(row.id,pageScope.api)
    if(!authorityCurrent(pageScope))return
    ElMessage.success('已确认生效，库存与凭证只记一次')
    loadData()
  } catch (error) {
    if(authorityCurrent(pageScope))handleError(error, { defaultMsg: '确认生效失败，请检查业务日期是否已到' })
  }finally{writing.value=false}
}

const deleteVisible = ref(false)
const deletingRow = ref(null)
const deleting = ref(false)
const refunded = ref(false)
const cashLabel = computed(() => props.orderType === 'sale' ? '收款' : '付款')

function askDelete(row) {
  deleteBinding=authority.capture()
  if(!authorityCurrent(deleteBinding))return
  deletingRow.value = row
  refunded.value = false
  deleteVisible.value = true
}

watch(authority.key, () => {
  clearTaxRateMemory()
  editRequest++
  createBinding=null;editBinding=null;deleteBinding=null;orderForm.dialogVisible.value=false;returnVisible.value=false;noInvoiceDialogVisible.value=false
  deleteVisible.value = false
  deletingRow.value = null
  refunded.value = false
  orderForm.editDialogVisible.value = false
})

// 默认让后端拒绝仍有有效收付款的订单。仅本次明确勾选才同时冲销资金。
async function cancelOrder(row) {
  const scope=deleteBinding
  if(!deleteVisible.value||!row||row!==deletingRow.value||deleting.value||!authorityCurrent(scope))return
  const withRefund = deleteVisible.value && row === deletingRow.value && refunded.value
  deleting.value = true
  try {
    await props.api.cancel(row.id, withRefund ? { cash_handling: 'refund' } : {},scope.api)
    if(!authorityCurrent(scope))return
    ElMessage.success('已删除，原单保留在已取消记录中')
    loadData()
  } catch (error) {
    if(authorityCurrent(scope))handleError(error, { defaultMsg: '删除失败，请查看单据状态和关联记录' })
  } finally {
    deleting.value = false
    if (deleteBinding === scope) {
      deleteVisible.value = false
      deletingRow.value = null
      refunded.value = false
      deleteBinding = null
    }
  }
}

const {
  list, loading, status, keyword, dateRange, statusFilter, pagination,
  loadData, search, resetFilters, exportData, getSummaries,
  orderForm, enumsStore, products, partners, loadOptions
} = useOrderPage({
  orderType: props.orderType,
  api: props.api,
  exportType: props.orderType === 'sale' ? 'sales' : 'purchases',
  // 未显式传 prop 时回落到 terminology 配置（sale/purchase 均默认带价）
  autoFillPrice: props.autoFillPrice ?? term.value.autoFillPrice
})

const highlightOrderId = ref(null)
let locatedOrderId = null
// 触发时机：列表每次加载完都尝试（待办进入时列表还没回来）；定位按参数值只
// 消费一次——翻页/重查不重复警告，重新带参进入才重试。定位失败显式警告，不静默。
watch([list, () => props.focusOrderId], () => {
  const id = props.focusOrderId
  if (id === null || id === locatedOrderId) return
  locatedOrderId = id
  const row = list.value.find(item => item.id === id)
  if (!row) {
    ElMessage.warning(`待定位的单据 #${id} 不在当前列表，可能已删除或不在当前页；请核对筛选条件后查找。`)
    return
  }
  highlightOrderId.value = id
})

function orderRowClass({ row }) {
  return highlightOrderId.value !== null && row.id === highlightOrderId.value ? 'row-focus' : ''
}

async function loadPartnerOptions() {
  const fn = props.orderType === 'sale'
    ? (p) => partnersApi.getCustomers(p)
    : (p) => partnersApi.getSuppliers(p)
  await loadOptions(fn)
}

function showCreate() {
  createBinding=authority.capture()
  if(!authorityCurrent(createBinding))return
  orderForm.resetForm({ ...props.defaultForm })
  orderForm.dialogVisible.value = true
  loadPartnerOptions()
}

function showNoInvoiceCreate() {
  loadPartnerOptions()
  noInvoiceDialogVisible.value = true
}

function onNoInvoiceSaved() {
  loadData()
}

// The typed edit response explicitly distinguishes null historical gross price
// from missing data; do not let form Number()/empty-string conversions invent facts.
function validSaleEdit(row) {
  const textOrNull=value=>value===null||typeof value==='string'
  const price=value=>(typeof value==='number'||(typeof value==='string'&&value.trim()!==''))&&Number.isFinite(Number(value))
  return Array.isArray(row.items)&&textOrNull(row.customer_name)&&typeof row.notes==='string'&&
    typeof row.customer_locked==='boolean'&&textOrNull(row.line_lock_reason)&&
    (typeof row.requires_tax_rate==='boolean'||(Boolean(row.line_lock_reason)&&row.requires_tax_rate===null))&&
    row.items.every(item=>item&&Number.isInteger(item.product_id)&&item.product_id>0&&
      textOrNull(item.product_name)&&Number.isInteger(item.quantity)&&item.quantity>0&&
      (item.gross_unit_price===null||price(item.gross_unit_price))&&price(item.unit_price))
}

async function showEdit(row) {
  const scope=authority.capture()
  if(writing.value||!authorityCurrent(scope)||!isDraft(row))return
  const request=++editRequest
  const current=()=>request===editRequest&&authorityCurrent(scope)
  // Another explicit selection invalidates the previous editor even in the same ledger.
  editBinding=null
  orderForm.editDialogVisible.value=false
  if (props.orderType === 'sale') {
    try {
      const detail = await ordersApi.getSaleForEdit(row.id,scope.api)
      if (!current()) return
      if (!detail || !isDraft(detail)) {
        ElMessage.warning('本单已锁定，请刷新后查看原单。')
        loadData()
        return
      }
      if (detail.id !== row.id || !validSaleEdit(detail)) {
        ElMessage.error('销售单编辑信息不完整，请刷新销售记录后重试')
        return
      }
      row = detail
    } catch (error) {
      if(current())handleError(error, { defaultMsg: '读取销售单编辑信息失败' })
      return
    }
  }
  const defaults = props.orderType === 'sale' ? {} : {
    supplier_id: row.supplier_id, tax_rate: row.tax_rate != null ? Number(row.tax_rate) : undefined,
    payment_method: row.payment_method, payment_status: row.payment_status,
    notes: row.notes || '',
  }
  if(!current())return
  editBinding=scope
  orderForm.setEditForm(row, defaults)
  orderForm.editDialogVisible.value = true
  loadPartnerOptions()
}

async function resolveCustomerId(name,scope) {
  if(!authorityCurrent(scope))return null
  if (props.orderType !== 'sale') return null
  if (!name?.trim()) return null
  try {
    return await ensureCustomerId({ name, partners: partners.value, createFn: partnersApi.createCustomer,scope })
  } catch (e) {
    // 用户在重名确认框点取消：不当作错误提示
    if (e?.cancelled) return null
    handleError(e, { defaultMsg: '创建客户失败，请核对客户名称后重试' })
    return null
  }
}

function onPartnerChange(name) {
  // A4 税率记忆：选定客户后预填其上次使用的税率（仅预填，可覆盖）
  if (props.orderType !== 'sale' || !name) return
  const remembered = getTaxRate(authority.key(), name)
  if (remembered != null) orderForm.form.value.tax_rate = remembered
}

function _showCreateFeedback(actual){
  orderForm.operationFeedback.value={
    show:true,type:'success',message:'已读回原订单 '+actual.order_no,
    details:[{label:'实际单据状态',value:actual.status},{label:'库存/凭证',value:'请从该原订单核对真实关联流水；不从表单数量推测已过账'}],
  }
}
async function readCreatedOrder(created,scope){
  if(!authorityCurrent(scope))return null
  const raw=created?.data,type=props.orderType==='sale'?'sale_order':'purchase_order'
  const direction=props.orderType==='sale'?'out':'in'
  const id=raw?.related_order_id,invoiceId=created?.entity_id
  if(created?.success!==true||created.operation!=='create'||created.entity_type!=='invoice'||
    !Number.isInteger(invoiceId)||invoiceId<=0||raw?.id!==invoiceId||
    typeof raw.invoice_no!=='string'||!raw.invoice_no.trim()||
    raw.direction!==direction||raw.is_red_invoice!==false||raw.related_order_type!==type||
    !Number.isInteger(id)||id<=0||(props.orderType==='sale'&&created.sale_order_id!==id))return null
  // Cross-check the exact saved invoice (canonical number is the backend's fact,
  // not a second normalization of the form). A wrong same-ledger related order
  // must never receive the draft's attachment or a successful write feedback.
  const invoice=await invoicesApi.getInvoice(invoiceId,scope.api)
  if(!authorityCurrent(scope)||invoice?.id!==invoiceId||invoice.invoice_no!==raw.invoice_no||
    invoice.direction!==direction||invoice.is_red_invoice!==false||invoice.related_order_type!==type||
    invoice.related_order_id!==id)return null
  const actual=await (props.orderType==='sale'?ordersApi.getSale(id,scope.api):ordersApi.getPurchase(id,scope.api))
  return authorityCurrent(scope)&&actual?.id===id&&actual.has_invoice===true&&actual.source_type==='invoice'&&
    typeof actual.order_no==='string'&&actual.order_no.trim()&&
    typeof actual.status==='string'&&actual.status.trim()?actual:null
}
async function pendingReadback(scope){
  if(!authorityCurrent(scope))return
  orderForm.dialogVisible.value=false
  ElMessage.warning('原次已提交，尚未核实关联订单；请回原单和凭证核对，不要重复提交。')
  await loadData()
}

async function _createSaleViaInvoice(keepOpen,scope) {
  if(!authorityCurrent(scope))return
  const attachment=orderDraftAttachment.value,attachmentBinding=attachmentScope.capture()
  const f = JSON.parse(JSON.stringify(orderForm.form.value))
  if (!f.invoice_no?.trim()) { ElMessage.warning('请输入发票号码'); return }
  if (!f.customer_name?.trim()) { ElMessage.warning('请输入客户/对方名称（发票必填）'); return }
  if (!Number.isFinite(Number(f.tax_rate))) { ElMessage.warning('请选择税率'); return }

  const validItems = f.items.filter(i => i.product_id && i.quantity > 0)
  if (validItems.length === 0) { ElMessage.warning('请至少添加一个有效商品'); return }

  // P2：发票驱动会在后端按名称静默复用/新建 Customer，提交前必须先走一次重名确认；
  // 本地预载命中直接复用，不额外请求。名称统一 trim，避免后端按原文匹配时再建一条。
  if (f.customer_name?.trim()) {
    const customerName = f.customer_name.trim()
    const customerId = await resolveCustomerId(customerName,scope)
    if (customerId == null||!authorityCurrent(scope)) return
    f.customer_name = customerName
    f.customer_id=customerId
  }

  const payload = await buildSaleInvoicePayload({ form: f, accountName: accountName.value, items: validItems,scope:scope.api })
  if(!authorityCurrent(scope))return
  const created=await invoicesApi.quickCreateInvoice(payload,scope.api)
  if(!authorityCurrent(scope))return
  let actual;try{actual=await readCreatedOrder(created,scope)}catch{await pendingReadback(scope);return}
  if(!actual){await pendingReadback(scope);return}
  if(attachment){
    await bindDraftAfterSave(attachment,'sale',actual.id,attachmentScope,attachmentBinding)
  }
  if(attachmentScope.same(attachmentBinding))orderDraftAttachment.value=null

  if(!authorityCurrent(scope))return
  if (f.customer_name?.trim()) {
    setTaxRate(scope.key, f.customer_name.trim(), Number(f.tax_rate))
  }

  if(!authorityCurrent(scope))return
  _showCreateFeedback(actual)
  if (keepOpen) {
    orderForm.form.value = keepHeaderClearItems(f)
  } else {
    ElMessage.success(term.value.feedback.createSuccess)
    orderForm.dialogVisible.value = false
  }
  loadData()
}

async function _createPurchase(keepOpen,scope) {
  if(!authorityCurrent(scope))return
  const attachment=orderDraftAttachment.value,attachmentBinding=attachmentScope.capture()
  const f = JSON.parse(JSON.stringify(orderForm.form.value))
  if (!f.invoice_no?.trim()) { ElMessage.warning('请输入发票号码'); return }
  const supplier = partners.value.find(s => s.id === Number(f.supplier_id))
  if (!supplier?.name) { ElMessage.warning('请选择供应商'); return }
  if (!Number.isFinite(Number(f.tax_rate))) { ElMessage.warning('请选择税率'); return }

  const validItems = f.items.filter(i => i.product_id && i.quantity > 0)
  if (validItems.length === 0) { ElMessage.warning('请至少添加一个有效商品'); return }

  try {
    // 采购与销售同走发票驱动（POST /api/purchases 已停用）
    const payload = await buildPurchaseInvoicePayload({
      form: f,
      accountName: accountName.value,
      supplierName: supplier.name,
      items: validItems,scope:scope.api,
    })
    if(!authorityCurrent(scope))return
    const created=await invoicesApi.quickCreateInvoice(payload,scope.api)
    if(!authorityCurrent(scope))return
    let actual;try{actual=await readCreatedOrder(created,scope)}catch{await pendingReadback(scope);return}
    if(!actual){await pendingReadback(scope);return}
    if(attachment){
      await bindDraftAfterSave(attachment,'purchase',actual.id,attachmentScope,attachmentBinding)
    }
    if(attachmentScope.same(attachmentBinding))orderDraftAttachment.value=null

    if(!authorityCurrent(scope))return
  _showCreateFeedback(actual)
    if (keepOpen) {
      orderForm.form.value = keepHeaderClearItems(f)
    } else {
      ElMessage.success(term.value.feedback.createSuccess)
      orderForm.dialogVisible.value = false
    }
    loadData()
  } catch (e) { if(authorityCurrent(scope))handleError(e, { defaultMsg: term.value.feedback.createError }) }
}

async function handleSave(keepOpen = false) {
  const scope=createBinding
  if(writing.value||!authorityCurrent(scope))return
  if (createDialogRef.value) {
    const valid = await createDialogRef.value.validate()
    if (!valid) return
  }
  if(writing.value||!authorityCurrent(scope)||createBinding!==scope)return
  writing.value=true
  try{if(props.orderType==='sale')await _createSaleViaInvoice(keepOpen,scope);else await _createPurchase(keepOpen,scope)}
  catch(e){if(authorityCurrent(scope))handleError(e,{defaultMsg:term.value.feedback.createError})}
  finally{writing.value=false}
}

async function saveSaleEdit(scope) {
  if(!authorityCurrent(scope))return
  const form = orderForm.editForm.value
  let patch
  try {
    patch = saleEditPatch(form)
  } catch (error) {
    ElMessage.warning(error.message)
    return
  }
  try {
    if (!form.customerLocked && form.customer_name !== form.original.customer_name) {
      const customerId = await resolveCustomerId(form.customer_name,scope)
      if (!customerId) {
        ElMessage.warning('请确认客户，不能直接清空原客户')
        return
      }
      patch.customer_id = customerId
    }
    if (Object.keys(patch).length) {
      if(!authorityCurrent(scope))return
      await props.api.update(form.id, patch,scope.api)
      if(!authorityCurrent(scope))return
      ElMessage.success('销售单修改成功')
      loadData()
    }
    orderForm.editDialogVisible.value = false
  } catch (error) {
    if(authorityCurrent(scope))handleError(error, { defaultMsg: term.value.feedback.editError })
  }
}

async function handleEditSave() {
  const scope=editBinding
  if(!authorityCurrent(scope)||writing.value)return
  if (props.orderType === 'sale'){writing.value=true;try{return await saveSaleEdit(scope)}finally{writing.value=false}}
  const validItems = orderForm.editForm.value.items.filter(i => i.product_id && i.quantity > 0)
  if (!validItems.length) {
    ElMessage.warning('请保留至少一行商品。要删除草稿，请回到列表选择删除。')
    return
  }
  writing.value=true
  try {
    const f = orderForm.editForm.value
    const items = validItems.map(i => ({
      product_id: i.product_id,
      quantity: i.quantity,
      unit_price: i.unit_price,
      ...(i.tax_rate == null ? {} : { tax_rate: i.tax_rate })
    }))
    const partnerId = f[term.value.partnerField]

    await props.api.update(f.id, buildOrderPayload({
      orderType: props.orderType,
      form: f,
      items,
      partnerId,
      includeDate: false
    }),scope.api)
    if(!authorityCurrent(scope))return

    ElMessage.success(`${term.value.orderLabel}修改成功`)
    orderForm.editDialogVisible.value = false
    loadData()
  } catch (e) { if(authorityCurrent(scope))handleError(e, { defaultMsg: term.value.feedback.editError }) }
  finally{writing.value=false}
}
</script>

<style scoped>
:deep(tr.row-focus > td.el-table__cell) { background-color: var(--warning-light) !important; }
.evidence-line {
  margin-bottom: 8px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
.suspended-hint {
  display: block;
  margin-top: 2px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
.order-scroll-hint {
  margin: 0 0 var(--spacing-2);
  color: var(--text-secondary);
  font-size: var(--font-size-xs);
}

/* 宽桌面把查询留在筛选条件旁；合计列保持原值和列位，只为标签留足两字宽。 */
@media (min-width: 1600px) and (hover: hover) and (pointer: fine) {
  .order-list-toolbar {
    justify-content: flex-start;
    gap: var(--spacing-4);
  }

  .order-list-toolbar :deep(.filter-bar-actions) { margin-inline-start: 0; }

  .order-list-table :deep(.el-table__footer-wrapper td:first-child .cell) {
    padding-inline: var(--spacing-1);
    white-space: nowrap;
  }
}
</style>
