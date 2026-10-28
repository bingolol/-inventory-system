import fs from 'node:fs'
import { request } from '@playwright/test'
import { loadIsolatedRuntime } from './isolated-runtime.js'

/**
 * 资金费用模块（费用管理、现金流量表）的隔离工作区预置数据。
 *
 * 隔离工作区默认只有商品主数据：费用列表的行内容断言需要至少一条费用，
 * 现金流量表的表头/操作列断言需要至少一条流水。预置走正式业务接口，
 * 不直接写库，也不依赖界面表单；重复调用时先查列表，已有数据就不重复创建。
 * 登录身份读取方式与 business-seed.js 一致：取隔离浏览器存储里的访问令牌。
 */

function pad(n) {
  return String(n).padStart(2, '0')
}

function localToday() {
  const d = new Date()
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
}

function localYearStart() {
  return `${new Date().getFullYear()}-01-01`
}

function readAuth(runtime) {
  const state = JSON.parse(fs.readFileSync(runtime.auth_state, 'utf8'))
  const origin = state.origins.find(entry => entry.localStorage?.some(item => item.name === 'auth_access_token'))
  if (!origin) throw new Error('隔离运行缺少登录令牌，无法预置资金费用数据。')
  const values = Object.fromEntries(origin.localStorage.map(item => [item.name, item.value]))
  const accountId = values.currentAccountId || values.auth_account_id
  if (!values.auth_access_token || !accountId) throw new Error('隔离运行登录信息不完整，无法预置资金费用数据。')
  return { token: values.auth_access_token, accountId }
}

async function createApi(runtime) {
  const { token, accountId } = readAuth(runtime)
  return request.newContext({
    baseURL: runtime.backend_url,
    extraHTTPHeaders: {
      'X-Instance-ID': runtime.identity.instance_id,
      'X-Account-ID': String(accountId),
      'X-Operator': 'user',
      Authorization: `Bearer ${token}`,
    },
  })
}

async function requireOk(response, label) {
  if (!response.ok()) {
    throw new Error(`${label}失败：${response.status()} ${await response.text()}`)
  }
  return response.json()
}

async function listTotal(api, pathname, params) {
  const payload = await requireOk(await api.get(pathname, { params }), `读取 ${pathname}`)
  return payload.total
}

/**
 * 确保当前账本至少有一条未付款费用（列表行断言、编辑/付款/冲红入口的数据前提）。
 * @returns {Promise<number>} 费用总数（至少为 1）
 */
export async function ensureExpense() {
  const runtime = loadIsolatedRuntime()
  const api = await createApi(runtime)
  try {
    const total = await listTotal(api, '/api/expenses', { page: 1, page_size: 1 })
    if (total > 0) return total

    await requireOk(await api.post('/api/expenses', {
      data: {
        category: '房租',
        functional_category: '管理费用',
        amount: '100.00',
        expense_date: localToday(),
        payment_method: 'company',
        description: 'E2E预置费用',
      },
    }), '创建预置费用')
    return 1
  } finally {
    await api.dispose()
  }
}

/**
 * 确保当前年度至少有一条现金流水（现金流水的表头、操作列断言的数据前提）。
 * @returns {Promise<number>} 流水总数（至少为 1）
 */
export async function ensureCashFlowTransaction() {
  const runtime = loadIsolatedRuntime()
  const api = await createApi(runtime)
  try {
    const total = await listTotal(api, '/api/cash-flows/transactions', {
      page: 1, page_size: 1, start_date: localYearStart(), end_date: localToday(),
    })
    if (total > 0) return total

    await requireOk(await api.post('/api/cash-flows/transactions', {
      data: {
        type: 'inflow',
        amount: '88.00',
        flow_category: 'operating',
        description: 'E2E预置流水',
        transaction_date: localToday(),
      },
    }), '创建预置现金流水')
    return 1
  } finally {
    await api.dispose()
  }
}
