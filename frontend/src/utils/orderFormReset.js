/**
 * 连续录单（A2）：保存并新增时表单只清明细行，保留表头字段。
 *
 * 发票号码必须清空——每张发票号唯一，保留会导致连续第二张必撞
 * INVOICE_DUPLICATE_NUMBER。
 */

export function keepHeaderClearItems(form) {
  return {
    ...form,
    id: null,
    total_price: null,
    invoice_no: '',
    ...('purpose' in form ? { purpose: null } : {}),
    items: [{ product_id: null, quantity: 1, unit_price: 0 }],
  }
}
