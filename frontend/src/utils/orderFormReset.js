/**
 * 连续录单（A2）：保存并新增时表单只清明细行，保留表头字段。
 */

export function keepHeaderClearItems(form) {
  return {
    ...form,
    id: null,
    total_price: null,
    items: [{ product_id: null, quantity: 1, unit_price: 0 }],
  }
}
