import { createPinia } from 'pinia'
import { useAccountStore } from '../../src/stores/account'
import { useAuthStore } from '../../src/stores/auth'

// 页面单测显式提供发现结果。空账、撤权、未登录测试仍使用空 Pinia。
export function setTestAccounts(store, accounts) {
  store.setAccounts(accounts.map(account => ({
    ledger_uid: Number(account.id).toString(16).padStart(32, '0'),
    lifecycle_state: 'active',
    lifecycle_revision: 1,
    membership_generation: 'workspace_admin',
    ...account,
  })))
}

export function createLedgerPinia() {
  const pinia = createPinia()
  const auth = useAuthStore(pinia)
  auth.username = 'test-admin'
  auth.accessToken = 'fixture-only'
  auth.expiresAt = Date.now() + 3600000
  const store = useAccountStore(pinia)
  store.bindInstance('test-instance')
  setTestAccounts(store, [{ id: 1, name: '虚构甲' }, { id: 2, name: '虚构乙' }])
  store.setCurrentAccount('1')
  return pinia
}

export const testBinding = {
  _boundAccountId: '1',
  _boundAuthSession: 0,
  _boundInstanceId: 'test-instance',
  _boundLedgerGrant: 'workspace_admin',
  _boundLedgerRevision: 1,
  _boundLedgerUid: '1'.padStart(32, '0'),
}
