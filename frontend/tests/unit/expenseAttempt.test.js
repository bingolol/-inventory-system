import { beforeEach, expect, it } from 'vitest'
import { expenseAttempt } from '../../src/utils/expenseAttempt'
import { createLedgerScope } from '../../src/utils/ledgerScope'
import { fixtureLedger } from './ledgerScopeFixture'

beforeEach(() => localStorage.clear())

it('保留未收到回执的原号，旧窗口不能清掉另一笔', () => {
  const { auth } = fixtureLedger()
  const open = () => expenseAttempt(createLedgerScope().capture(), auth.username)
  const original = open()
  const stale = open()
  const id = original.reserve()
  expect(original.reserve()).toBe(id)
  expect(open().reserve()).toBe(id)
  expect(() => stale.reserve()).toThrow('待核费用')
  open().acknowledge()
  const next = open().reserve()
  expect(next).not.toBe(id)
  original.acknowledge()
  expect(open().id).toBe(next)
})

it('身份和账套隔离，当前授权待核时拒绝取号', () => {
  const { auth, store } = fixtureLedger()
  const scope = createLedgerScope()
  const id = expenseAttempt(scope.capture(), auth.username).reserve()
  expect(expenseAttempt(scope.capture(), '另一人').id).toBeNull()
  store.setCurrentAccount(22)
  expect(expenseAttempt(scope.capture(), auth.username).id).toBeNull()
  store.setCurrentAccount(11)
  expect(expenseAttempt(scope.capture(), auth.username).id).toBe(id)
  expect(() => expenseAttempt({ ...scope.capture(), writable: false }, auth.username)).toThrow()
})
