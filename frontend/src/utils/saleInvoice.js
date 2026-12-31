/**
 * 销售单/采购单 → 发票 payload 构造（POST /api/invoices/quick）
 *
 * 口径（全链路不含税，与后端 SaleItemCreate/InvoiceItemCreate 一致）：
 * - 表单行单价 = 不含税单价（Product.sale_price_l3 即不含税售价，自动带出即用）
 * - 行金额 = round2(quantity × unit_price)（结构性明细合计，两端同式，后端校验兜底）
 * - 行税额、行含税、整票三件套 → 后端唯一真相源 utils/price.py（T3/#115，
 *   开票边界一次算定，ADR 0004）
 *
 * is_red_invoice 必填（T4 删了声明层默认）：本入口只开蓝字发票——红字冲销一律走
 * RedInvoiceDialog（/api/invoices/quick 带 is_red_invoice=true + 原票关联），
 * 所以这里传 false 是业务事实，不是兜底默认。
 */
import { deriveAmounts } from '../api/invoices'

// 结构性明细舍入（数量×单价、Σ 求和），不属于价税分离口径域——见规则归属表
const round2 = (v) => Math.round((Number(v) + Number.EPSILON) * 100) / 100

const toNum = (result) => ({
  amount_without_tax: Number(result.amount_without_tax),
  tax_amount: Number(result.tax_amount),
  amount_with_tax: Number(result.amount_with_tax),
})

async function buildAmounts(form, items,scope) {
  const rawRate = form.tax_rate
  const hasDefaultRate = rawRate !== null && rawRate !== undefined && rawRate !== '' && Number.isFinite(Number(rawRate))
  const defaultRate = hasDefaultRate ? Number(rawRate) : null

  const prepared = (items || []).map((it) => {
    const rate = it.tax_rate != null && it.tax_rate !== '' ? Number(it.tax_rate) : (hasDefaultRate ? defaultRate : 0)
    const lineAmount = round2(it.quantity * it.unit_price)
    return {
      product_id: it.product_id,
      quantity: it.quantity,
      // 单价保持全精度下发：后端按「数量 × 单价」重算行净额（line_amount_from），
      // 这里截成 2 位会出现「净额(123.50) + 税额(1.23) ≠ 含税(124.69)」的行不平。
      unit_price: it.unit_price,
      rate,
      lineAmount,
    }
  })

  // 行税额与行含税：批量走后端唯一真相源
  const { results: lineDerived } = await deriveAmounts(
    prepared.map((p) => ({ mode: '不含税金额', amount_without_tax: p.lineAmount, tax_rate: p.rate })),scope
  )

  let amountWithoutTax = 0
  let taxAmount = 0
  const invoiceItems = prepared.map((p, i) => {
    const line = toNum(lineDerived[i])
    amountWithoutTax += line.amount_without_tax
    taxAmount += line.tax_amount
    return {
      product_id: p.product_id,
      quantity: p.quantity,
      unit_price: p.unit_price,
      tax_rate: p.rate,
      tax_amount: line.tax_amount,
      amount_with_tax: line.amount_with_tax,
    }
  })

  // 整票含税合成：同一真相源
  amountWithoutTax = round2(amountWithoutTax)
  taxAmount = round2(taxAmount)
  const { results: compose } = await deriveAmounts([
    { mode: '含税合成', amount_without_tax: amountWithoutTax, tax_amount: taxAmount },
  ],scope)
  const amountWithTax = Number(compose[0].amount_with_tax)

  const rates = [...new Set(invoiceItems.map(it => it.tax_rate))]
  return {
    hasDefaultRate,
    defaultRate,
    summaryRate: rates.length === 1 ? rates[0] : null,
    amountWithoutTax,
    taxAmount,
    amountWithTax,
    invoiceItems,
  }
}

export async function buildSaleInvoicePayload({ form, accountName, items,scope }) {
  const { summaryRate, amountWithoutTax, taxAmount, amountWithTax, invoiceItems } = await buildAmounts(form, items,scope)
  return {
    invoice_no: form.invoice_no,
    direction: 'out',
    invoice_type: form.invoice_type || 'ordinary',
    amount_with_tax: amountWithTax,
    amount_without_tax: amountWithoutTax,
    tax_amount: taxAmount,
    tax_rate: summaryRate,
    counterparty_name: form.customer_name,
    partner_id: form.customer_id,
    seller_name: accountName || '',
    buyer_name: form.customer_name,
    issue_date: form.business_date,
    business_date: form.business_date,
    items: invoiceItems,
    sale_order_action: 'auto_create',
    is_red_invoice: false,
    notes: form.notes || '',
  }
}

export async function buildPurchaseInvoicePayload({ form, accountName, supplierName, items,scope }) {
  const { summaryRate, amountWithoutTax, taxAmount, amountWithTax, invoiceItems } = await buildAmounts(form, items,scope)
  return {
    invoice_no: form.invoice_no,
    direction: 'in',
    invoice_type: form.invoice_type || 'ordinary',
    amount_with_tax: amountWithTax,
    amount_without_tax: amountWithoutTax,
    tax_amount: taxAmount,
    tax_rate: summaryRate,
    counterparty_name: supplierName || '',
    partner_id: form.supplier_id,
    seller_name: supplierName || '',
    buyer_name: accountName || '',
    issue_date: form.business_date,
    business_date: form.business_date,
    items: invoiceItems,
    purchase_order_action: 'auto_create',
    purpose: form.purpose,
    payment_method: form.payment_method || 'company',
    is_red_invoice: false,
    notes: form.notes || '',
  }
}
