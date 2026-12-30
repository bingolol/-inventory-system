
/** 无票单暂存原次请求，范围限定当前标签、服务实例、账本、入口和登录人。 */
const PREFIX = 'inventory:no-invoice-attempt:v1:'

export function noInvoiceAttemptScope(instanceId, accountId, orderType, username) {
  if (!instanceId || !accountId || !username || !['sale', 'purchase'].includes(orderType)) return null
  const key = PREFIX + JSON.stringify([instanceId, accountId, orderType, username])
  return { key, instanceId, accountId, orderType, username }
}

export function readNoInvoiceAttempt(scope) {
  const raw = sessionStorage.getItem(scope.key)
  if (raw === null) return null
  const payload = JSON.parse(raw)
  if (!payload || typeof payload.idempotency_key !== 'string' || !payload.idempotency_key ||
      !Array.isArray(payload.items) || !payload.items.length || typeof payload.business_date !== 'string') {
    throw new Error('原次请求暂存不可读取，请先核对原单。')
  }
  return payload
}

export function saveNoInvoiceAttempt(scope, payload) {
  if (readNoInvoiceAttempt(scope)) throw new Error('本账本已有待核对的无票单。')
  sessionStorage.setItem(scope.key, JSON.stringify(payload))
}

export function clearNoInvoiceAttempt(scope, idempotencyKey) {
  if (readNoInvoiceAttempt(scope)?.idempotency_key === idempotencyKey) {
    sessionStorage.removeItem(scope.key)
  }
}

/** 明确的业务拒绝才清除首次暂存；没收到回执、超时、5xx 都不能说明未入账。 */
export function isRejectedNoInvoiceAttempt(error) {
  const { status, data } = error?.response ?? {}
  return [400, 404, 409, 422].includes(status) && [
    'VALIDATION_ERROR', 'PRODUCT_NOT_FOUND', 'SUPPLIER_NOT_FOUND',
    'ORDER_STATUS_MANUAL_FORBIDDEN', 'TRUTH_SOURCE_FIELD_MISSING', 'PERIOD_CLOSED',
    'INSUFFICIENT_STOCK',
  ].includes(data?.error?.code)
}
