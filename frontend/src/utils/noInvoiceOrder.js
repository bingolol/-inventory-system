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
  if(form.payment_method==='private_advance'){payload.advancer_name=form.advancer_name?.trim();payload.advance_date=form.advance_date}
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
  const amount = value => value == null || value === '' || !Number.isFinite(Number(value)) ? null : Number(value)
  const totalPrice = amount(data.total_price)
  const taxAmount = amount(data.tax_amount)
  const current = data.current || null
  const originalAdvance=data.personal_advance??data.original_receipt?.personal_advance??null
  const personalAdvanceOriginal=originalAdvance&&Number.isInteger(originalAdvance.advance_id)&&originalAdvance.advance_id>0&&originalAdvance.advancer_name&&originalAdvance.advance_date&&amount(originalAdvance.amount)!==null?originalAdvance:null
  const currentAdvance=current?.personal_advance
  const personalAdvanceCurrent=personalAdvanceOriginal&&currentAdvance?.advance_id===personalAdvanceOriginal.advance_id&&typeof currentAdvance.is_reversed==='boolean'?currentAdvance:null
  const originalFactsAvailable = data.original_facts_available === true && totalPrice !== null && taxAmount !== null
  const canAcknowledge = originalFactsAvailable && current != null &&
    ['posted', 'reversed', 'not_posted'].includes(current.posting_status)
  return {
    orderType,
    orderNo: data.order_no || '',
    totalPrice,
    taxAmount,
    netAmount: totalPrice === null || taxAmount === null ? null : totalPrice - taxAmount,
    current,personalAdvanceOriginal,personalAdvanceCurrent,
    originalFactsAvailable,
    canAcknowledge,
    inventoryAccountCode: data.inventory_account_code || '',
    paymentStatus: data.payment_status || '',
    idempotentReplay: data.idempotent_replay === true,
  }
}
