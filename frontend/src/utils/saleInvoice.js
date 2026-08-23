/**
 * 销售单 → 销项发票 payload 构造（POST /api/invoices/quick）
 *
 * 表单中用户输入的是含税零售价；后端 InvoiceItemCreate.unit_price 为不含税单价。
 * 价税分离在此执行且仅此一次（BR-27：边界侧 split 一次，之后不再推导）。
 * 行金额口径与后端 _invoice.py 一致：line_total = quantity × unit_price 后按两位小数聚合。
 */

const round = (v, dp) => {
  const f = Math.pow(10, dp)
  return Math.round((Number(v) + Number.EPSILON) * f) / f
}

const round2 = (v) => round(v, 2)
const round6 = (v) => round(v, 6)

export function buildSaleInvoicePayload({ form, accountName, items }) {
  const defaultRate = Number(form.tax_rate)
  const hasDefaultRate = Number.isFinite(defaultRate)

  let amountWithTax = 0
  let amountWithoutTax = 0
  const invoiceItems = items.map((it) => {
    const rate = it.tax_rate != null && it.tax_rate !== '' ? Number(it.tax_rate) : (hasDefaultRate ? defaultRate : 0)
    const exclPrice = rate > 0 ? round6(it.unit_price / (1 + rate)) : round6(it.unit_price)
    amountWithTax += round2(it.quantity * it.unit_price)
    amountWithoutTax += round2(it.quantity * exclPrice)
    return {
      product_id: it.product_id,
      quantity: it.quantity,
      unit_price: exclPrice,
      tax_rate: rate,
    }
  })

  amountWithTax = round2(amountWithTax)
  amountWithoutTax = round2(amountWithoutTax)

  return {
    invoice_no: form.invoice_no,
    direction: 'out',
    invoice_type: form.invoice_type || 'ordinary',
    amount_with_tax: amountWithTax,
    amount_without_tax: amountWithoutTax,
    tax_amount: round2(amountWithTax - amountWithoutTax),
    tax_rate: hasDefaultRate ? defaultRate : 0,
    counterparty_name: form.customer_name,
    seller_name: accountName || '',
    buyer_name: form.customer_name,
    issue_date: form.business_date,
    items: invoiceItems,
    sale_order_action: 'auto_create',
    notes: form.notes || '',
  }
}
