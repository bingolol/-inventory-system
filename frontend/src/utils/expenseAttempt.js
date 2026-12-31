import { newRequestId } from './requestId'

// Persist only the opaque request ID. Amounts, attachments and login secrets stay out
// of storage. Sessions can change; the server checks the current grant on every read.
export function expenseAttempt(scope, username, storage = window.localStorage) {
  const { _boundInstanceId, _boundAccountId, _boundLedgerUid } = scope.api
  if (!scope.verified || !scope.writable || !username) throw new Error('账套或身份未核实')
  const key = 'pending-expense:' + JSON.stringify([_boundInstanceId, _boundAccountId, _boundLedgerUid, username])
  const read = () => storage.getItem(key)
  let id = read()
  return {
    get id() { return id },
    reserve() {
      // A second open window must not silently replace another unresolved request.
      const current = read()
      if (current && current !== id) throw new Error('另一窗口有待核费用，请重新打开新增费用核对原单')
      if (!id) id = newRequestId()
      storage.setItem(key, id)
      if (read() !== id) throw new Error('无法保留费用请求编号，未提交')
      return id
    },
    acknowledge() {
      if (id && read() === id) storage.removeItem(key)
    },
  }
}
