export function newRequestId() {
  if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID()
  return `pay-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`
}
