import { deriveAmounts } from '../api/invoices'

function toNumber(v) {
  if (v === null || v === undefined || v === '') return 0
  const n = Number(v)
  return Number.isNaN(n) ? 0 : n
}

const ZEROS = { amount_without_tax: 0, tax_amount: 0, amount_with_tax: 0 }

function toNumbers(result) {
  return {
    amount_without_tax: Number(result.amount_without_tax),
    tax_amount: Number(result.tax_amount),
    amount_with_tax: Number(result.amount_with_tax),
  }
}

/**
 * 发票录入金额推导预填（T3/#115）。
 *
 * 计算权在后端唯一真相源 backend/utils/price.py（ROUND_HALF_UP），
 * 本文件不含任何算术公式。输入不完整时返回零值，由用户手填票面。
 */
export async function calculateInvoiceAmounts(amountWithTax, amountWithoutTax, taxRate, mode) {
  const a = toNumber(amountWithTax)
  const b = toNumber(amountWithoutTax)
  const r = toNumber(taxRate)

  if (mode === '价税合计' && a > 0) {
    const { data } = await deriveAmounts([{ mode: '价税合计', amount_with_tax: a, tax_rate: r }])
    return toNumbers(data.results[0])
  }
  if (mode === '不含税金额' && b > 0) {
    const { data } = await deriveAmounts([{ mode: '不含税金额', amount_without_tax: b, tax_rate: r }])
    return toNumbers(data.results[0])
  }
  return { ...ZEROS }
}
