/**
 * 销售单 → 销项发票 payload 构造（POST /api/invoices/quick）
 *
 * 口径（全链路不含税，与后端 SaleItemCreate/InvoiceItemCreate 一致）：
 * - 表单行单价 = 不含税单价（Product.sale_price_l3 即不含税售价，自动带出即用）
 * - 行税额 = round2(quantity × unit_price × tax_rate)
 * - amount_without_tax = Σ round2(行金额)
 * - tax_amount = Σ 行税额（边界侧一次算定，之后不再推导，BR-27）
 * - amount_with_tax = amount_without_tax + tax_amount
 */

const round = (v, dp) => {
  const f = Math.pow(10, dp)
  return Math.round((Number(v) + Number.EPSILON) * f) / f
}

const round2 = (v) => round(v, 2)

function buildAmounts(form, items) {
  const rawRate = form.tax_rate
  const hasDefaultRate = rawRate !== null && rawRate !== undefined && rawRate !== '' && Number.isFinite(Number(rawRate))
  const defaultRate = hasDefaultRate ? Number(rawRate) : null

  let amountWithoutTax = 0
  let taxAmount = 0
  const invoiceItems = (items || []).map((it) => {
    const rate = it.tax_rate != null && it.tax_rate !== '' ? Number(it.tax_rate) : (hasDefaultRate ? defaultRate : 0)
    const lineAmount = round2(it.quantity * it.unit_price)
    const lineTax = round2(lineAmount * rate)
    amountWithoutTax += lineAmount
    taxAmount += lineTax
    return {
      product_id: it.product_id,
      quantity: it.quantity,
      unit_price: round2(it.unit_price),
      tax_rate: rate,
      tax_amount: lineTax,
      amount_with_tax: round2(lineAmount + lineTax),
    }
  })

  const rates = [...new Set(invoiceItems.map(it => it.tax_rate))]
  return {
    hasDefaultRate,
    defaultRate,
    summaryRate: rates.length === 1 ? rates[0] : null,
    amountWithoutTax: round2(amountWithoutTax),
    taxAmount: round2(taxAmount),
    invoiceItems,
  }
}

export function buildSaleInvoicePayload({ form, accountName, items }) {
  const { summaryRate, amountWithoutTax, taxAmount, invoiceItems } = buildAmounts(form, items)
  return {
    invoice_no: form.invoice_no,
    direction: 'out',
    invoice_type: form.invoice_type || 'ordinary',
    amount_with_tax: round2(amountWithoutTax + taxAmount),
    amount_without_tax: amountWithoutTax,
    tax_amount: taxAmount,
    tax_rate: summaryRate,
    counterparty_name: form.customer_name,
    seller_name: accountName || '',
    buyer_name: form.customer_name,
    issue_date: form.business_date,
    items: invoiceItems,
    sale_order_action: 'auto_create',
    notes: form.notes || '',
  }
}

export function buildPurchaseInvoicePayload({ form, accountName, supplierName, items }) {
  const { summaryRate, amountWithoutTax, taxAmount, invoiceItems } = buildAmounts(form, items)
  return {
    invoice_no: form.invoice_no,
    direction: 'in',
    invoice_type: form.invoice_type || 'ordinary',
    amount_with_tax: round2(amountWithoutTax + taxAmount),
    amount_without_tax: amountWithoutTax,
    tax_amount: taxAmount,
    tax_rate: summaryRate,
    counterparty_name: supplierName || '',
    seller_name: supplierName || '',
    buyer_name: accountName || '',
    issue_date: form.business_date,
    items: invoiceItems,
    purchase_order_action: 'auto_create',
    payment_method: form.payment_method || 'company',
    notes: form.notes || '',
  }
}
