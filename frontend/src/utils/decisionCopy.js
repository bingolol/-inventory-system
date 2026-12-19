export function stockCountDecision(count) {
  return [
    `商品：${count.product_name}`,
    `当前库存：${count.current_quantity}`,
    `盘点后的实数：${count.quantity}`,
    '确认后，库存会改为盘点后的实数。',
  ].join('\n')
}
