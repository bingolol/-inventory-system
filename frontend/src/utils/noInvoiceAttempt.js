/** 仅识别历史标签是否有待人工回查的原次，不读取业务正文或迁移身份。 */
export function legacyNoInvoiceAttemptPresent({ instanceId, accountId, orderType, username }) {
  const key = 'inventory:no-invoice-attempt:v1:' + JSON.stringify([instanceId, accountId, orderType, username])
  return sessionStorage.getItem(key) !== null
}
