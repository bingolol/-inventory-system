// 保存备注或附件时不发送明细，避免触发重新出库和记账。
export function saleEditFields(row) {
  const items = row.items.map(item => ({
    product_id: item.product_id,
    product_name: item.product_name,
    quantity: Number(item.quantity),
    gross_unit_price: item.gross_unit_price == null ? null : Number(item.gross_unit_price),
    unit_price: Number(item.unit_price),
  }))
  const fields = {
    items,
    customer_name: row.customer_name ?? '',
    notes: row.notes ?? '',
    image_url: row.image_url ?? '',
    tax_rate: null,
  }
  return {
    ...fields,
    customerLocked: row.customer_locked,
    lockReason: row.line_lock_reason,
    requiresTaxRate: row.requires_tax_rate,
    original: { ...fields, items: items.map(item => ({ ...item })) },
  }
}

export function saleEditPatch(form) {
  const { original, items } = form
  const patch = {}
  for (const key of ['notes', 'image_url']) {
    if (form[key] !== original[key]) patch[key] = form[key]
  }
  if (form.lockReason) return patch
  if (!items.length) throw new Error('请保留至少一行商品。整单作废请回到列表选择删除。')
  const changed = items.length !== original.items.length || items.some((row, index) =>
    ['product_id', 'quantity', 'gross_unit_price'].some(key => row[key] !== original.items[index][key]))
  if (!changed && form.tax_rate == null) return patch
  patch.items = items.map(({ product_id, quantity, gross_unit_price }) => {
    if (!product_id || !Number.isInteger(quantity) || quantity < 1 || !(gross_unit_price > 0)) {
      throw new Error('请逐行填写商品、正整数数量和大于零的含税成交单价')
    }
    const line = { product_id, quantity, gross_unit_price }
    if (form.tax_rate != null) line.tax_rate = form.tax_rate
    return line
  })
  return patch
}

// 行小计按六位单价计算，逐行舍入到分再合计。未登记价格时合计保持空。
export function saleLineCents({ quantity, gross_unit_price }) {
  if (!(gross_unit_price > 0) || !Number.isInteger(quantity) || quantity < 1) return null
  if (!Number.isFinite(gross_unit_price)) return null
  const micros = BigInt(Math.round(gross_unit_price * 1e6))
  return Number((micros * BigInt(quantity) + 5000n) / 10000n)
}
