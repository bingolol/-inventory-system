import fs from 'node:fs'
import { request } from '@playwright/test'

export function readIsolatedAuth(runtime, purpose = '隔离运行') {
  const state = JSON.parse(fs.readFileSync(runtime.auth_state, 'utf8'))
  const origin = state.origins.find(entry =>
    entry.localStorage?.some(item => item.name === 'auth_access_token'))
  if (!origin) throw new Error(`${purpose}缺少登录令牌，无法预置数据。`)
  const values = Object.fromEntries(origin.localStorage.map(item => [item.name, item.value]))
  const accountId = values.currentAccountId || values.auth_account_id
  if (!values.auth_access_token || !accountId) {
    throw new Error(`${purpose}登录信息不完整，无法预置数据。`)
  }
  return { token: values.auth_access_token, accountId, ledgerUid: values.currentLedgerUid }
}

export async function createIsolatedApi(runtime, purpose = '隔离运行') {
  const { token, accountId, ledgerUid } = readIsolatedAuth(runtime, purpose)
  if (!ledgerUid) throw new Error(`${purpose}缺少已选账本代际，禁止预置数据。`)
  return request.newContext({
    baseURL: runtime.backend_url,
    extraHTTPHeaders: {
      'X-Instance-ID': runtime.identity.instance_id,
      'X-Account-ID': String(accountId),
      'X-Ledger-UID': ledgerUid,
      'X-Operator': 'user',
      Authorization: `Bearer ${token}`,
    },
  })
}
