/**
 * 无票采购 / 无票销售 的录入契约与展示口径
 *
 * 两个正式入口（POST /api/purchases/no-invoice、POST /api/sales/no-invoice）与
 * 发票驱动是两条独立通道：
 * - 无票采购：行单价是**实际成交单价**，直接进存货成本，没有票面税率/税额，
 *   请求体不含 invoice_no / tax_rate / tax_amount（后端显式拒绝伪造票面）。
 * - 无票销售：行单价是**含税成交单价**（gross_unit_price，顾客实付的钱），
 *   不含税收入与销项税由后端按身份征收率分离，界面只展示后端算出的结果。
 * - 幂等键由表单会话持有：同一笔重试沿用同一个键，提交成功后换新键。
 *
 * 金额显示一律用后端返回的 total_price / tax_amount，前端只做减法展示，
 * 不手写价税分离公式（护栏 G-29 拦截前端推导）。
 */

/** 幂等键：优先 crypto.randomUUID，缺失时退回时间戳 + 随机串（同一表单会话内复用）。 */
export function createIdempotencyKey() {
  const cryptoApi = typeof globalThis !== 'undefined' ? globalThis.crypto : undefined
  if (cryptoApi && typeof cryptoApi.randomUUID === 'function') {
    return `no-invoice-${cryptoApi.randomUUID()}`
  }
  return `no-invoice-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`
}

/** 采购用途 → 存货科目（与 backend/domain/purchase_purpose.py 的映射同口径）。 */
export const PURCHASE_PURPOSE_OPTIONS = [
  { value: 'materials', label: '材料（进 1403 原材料）' },
  { value: 'resale', label: '商品（进 1405 库存商品）' },
]

const _partnerId = (value) => {
  if (value === null || value === undefined || value === '') return null
  const id = Number(value)
  return Number.isFinite(id) && id > 0 ? id : null
}

const _evidence = (text) => {
  const trimmed = (text || '').trim()
  return trimmed ? trimmed : undefined
}

/**
 * 无票销售请求体：customer_id 可空（散客）；tax_rate 只在调用方显式给出时上传
 * （小规模由后端按政策征收率取档，一般纳税人必填）。
 */
export function buildNoInvoiceSalePayload({ form, items, idempotencyKey }) {
  const payload = {
    business_date: form.business_date,
    payment_status: form.payment_status,
    items: (items || []).map(item => ({
      product_id: item.product_id,
      quantity: item.quantity,
      gross_unit_price: item.gross_unit_price,
    })),
    idempotency_key: idempotencyKey,
    notes: form.notes || '',
  }
  const customerId = _partnerId(form.partner_id)
  if (customerId !== null) payload.customer_id = customerId
  const evidence = _evidence(form.evidence)
  if (evidence) payload.evidence = evidence
  const rawRate = form.tax_rate
  if (rawRate !== null && rawRate !== undefined && rawRate !== '') {
    payload.tax_rate = rawRate
  }
  return payload
}

/** 无票采购请求体：不含 invoice_no / tax_rate / tax_amount（无票就没有票面）。 */
export function buildNoInvoicePurchasePayload({ form, items, idempotencyKey }) {
  const payload = {
    supplier_id: _partnerId(form.partner_id),
    business_date: form.business_date,
    payment_method: form.payment_method,
    payment_status: form.payment_status,
    purpose: form.purpose,
    items: (items || []).map(item => ({
      product_id: item.product_id,
      quantity: item.quantity,
      unit_price: item.unit_price,
    })),
    idempotency_key: idempotencyKey,
    notes: form.notes || '',
  }
  const evidence = _evidence(form.evidence)
  if (evidence) payload.evidence = evidence
  return payload
}

/** 列表来源形态徽标文案：空值表示旧单来源未知，不按有无票号反推。 */
export function sourceTypeLabel(sourceType) {
  if (sourceType === 'no_invoice') return '无票'
  if (sourceType === 'invoice') return '有票'
  return '未标'
}

/** 列表来源形态徽标样式（沿用列表现有 status-badge 类）。 */
export function sourceTypeBadgeClass(sourceType) {
  if (sourceType === 'no_invoice') return 'warning'
  if (sourceType === 'invoice') return 'success'
  return 'info'
}

/**
 * 提交结果摘要：金额全部取后端返回，不含税收入 = 含税合计 − 销项税（只做减法展示）。
 */
export function summarizeNoInvoiceResult({ orderType, response }) {
  const data = (response && response.data) || {}
  const totalPrice = Number(data.total_price ?? 0)
  const taxAmount = Number(data.tax_amount ?? 0)
  return {
    orderType,
    orderNo: data.order_no || '',
    totalPrice,
    taxAmount,
    netAmount: totalPrice - taxAmount,
    inventoryAccountCode: data.inventory_account_code || '',
    paymentStatus: data.payment_status || '',
    idempotentReplay: data.idempotent_replay === true,
  }
}
