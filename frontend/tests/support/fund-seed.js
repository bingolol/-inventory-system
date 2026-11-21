import { loadIsolatedRuntime } from './isolated-runtime.js'
import { createIsolatedApi } from './isolated-api.js'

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
  const api = await createIsolatedApi(runtime, '资金费用预置')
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
        payment_status: 'unpaid',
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
  const api = await createIsolatedApi(runtime, '资金费用预置')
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

/** 银行流水冲红界面 e2e 的目标流水描述（预置与界面定位共用） */
export const BANK_REVERSE_TARGET_DESCRIPTION = 'E2E红冲待冲流水'
export const BANK_REVERSE_CANCEL_DESCRIPTION = 'E2E红冲取消用例流水'
const BANK_REVERSE_ACCOUNT_NAME = 'E2E红冲测试银行'

async function ensureBankReverseTargetTx(api, bankAccountId, description) {
  const payload = await requireOk(await api.get('/api/bank-transactions', {
    params: { bank_account_id: bankAccountId, page_size: 100 },
  }), '读取银行流水')
  const existing = (payload.items || []).find(t => t.description === description && !t.is_reversed)
  if (existing) return existing

  // reference_no 留空：不参与银行流水号唯一性，测试也不需要流水号
  return await requireOk(await api.post('/api/bank-transactions', {
    data: {
      bank_account_id: bankAccountId,
      transaction_type: 'inflow',
      amount: '100.00',
      transaction_date: `${localToday()}T09:00:00`,
      description,
    },
  }), `创建预置银行流水：${description}`)
}

/**
 * 银行流水冲红界面 e2e（bank-transactions.spec）的预置数据：
 * 专属银行账户 + 一条用于确认冲红的目标流水 + 一条用于取消路径的目标流水。
 * 预置走正式业务接口，重复调用时先查列表，已有未冲红目标就复用（重跑安全）。
 * @returns {Promise<{account: object, target: object, cancelTarget: object, balanceBefore: number}>}
 *   balanceBefore 为预置完成后的账户余额（冲红断言基线：镜像行余额 = 余额 - 100）
 */
export async function ensureBankReverseTargets() {
  const runtime = loadIsolatedRuntime()
  const api = await createIsolatedApi(runtime, '银行流水冲红预置')
  try {
    const accountsPayload = await requireOk(await api.get('/api/bank-accounts'), '读取银行账户')
    let account = (accountsPayload.items || []).find(a => a.bank_name === BANK_REVERSE_ACCOUNT_NAME)
    if (!account) {
      account = await requireOk(await api.post('/api/bank-accounts', {
        data: {
          bank_name: BANK_REVERSE_ACCOUNT_NAME,
          account_number: 'E2E-REV-0001',
          // 开户必须 0 余额：期初余额要走期初余额功能过账总账，开户直录会被后端拒绝
          balance: '0.00',
          description: '银行流水冲红界面 e2e 预置账户',
        },
      }), '创建预置银行账户')
    }

    const target = await ensureBankReverseTargetTx(api, account.id, BANK_REVERSE_TARGET_DESCRIPTION)
    const cancelTarget = await ensureBankReverseTargetTx(api, account.id, BANK_REVERSE_CANCEL_DESCRIPTION)

    const fresh = await requireOk(await api.get('/api/bank-accounts'), '读取银行账户余额')
    const withBalance = (fresh.items || []).find(a => a.id === account.id) || account
    return { account: withBalance, target, cancelTarget, balanceBefore: Number(withBalance.balance) }
  } finally {
    await api.dispose()
  }
}
