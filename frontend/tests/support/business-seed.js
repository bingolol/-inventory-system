import fs from 'node:fs'
import { request } from '@playwright/test'
import { loadIsolatedRuntime } from './isolated-runtime.js'

/**
 * 业务单据模块的隔离工作区预置数据。
 *
 * 采购/销售列表的行内容断言需要至少一张单据；隔离工作区默认只有商品主数据。
 * 预置走正式业务接口（POST /api/invoices/quick，与界面新建采购/销售同一路径），
 * 不直接写库，也不依赖列表页面的表单交互，避免用例本身又被表单选择器拖慢。
 */

const today = () => new Date().toISOString().slice(0, 10)
const unique = () => `${Date.now()}${Math.floor(Math.random() * 1000)}`

function readAuth(runtime) {
  const state = JSON.parse(fs.readFileSync(runtime.auth_state, 'utf8'))
  const origin = state.origins.find(entry => entry.localStorage?.some(item => item.name === 'auth_access_token'))
  if (!origin) throw new Error('隔离运行缺少登录令牌，无法预置业务单据。')
  const values = Object.fromEntries(origin.localStorage.map(item => [item.name, item.value]))
  const accountId = values.currentAccountId || values.auth_account_id
  if (!values.auth_access_token || !accountId) throw new Error('隔离运行登录信息不完整，无法预置业务单据。')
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

// 创建类接口返回 OperationResult（业务对象在 data 里），列表接口直接返回对象
function unwrapCreated(payload) {
  return payload && payload.operation && payload.data ? payload.data : payload
}

async function listItems(api, pathname, params = {}) {
  return requireOk(await api.get(pathname, { params: { page: 1, page_size: 100, ...params } }), `读取 ${pathname}`)
}

async function ensureProduct(api) {
  const products = await listItems(api, '/api/products', { page_size: 1000 })
  const product = products.items.find(item => item.track_inventory) || products.items[0]
  if (product) return product
  return unwrapCreated(await requireOk(await api.post('/api/products', {
    data: { name: 'E2E预置商品', sku: 'E2E-SEED', unit: '个', track_inventory: true, purchase_price: 10, sale_price: 10 },
  }), '创建预置商品'))
}

async function ensureSupplier(api) {
  const suppliers = await listItems(api, '/api/suppliers')
  if (suppliers.items.length > 0) return suppliers.items[0]
  return unwrapCreated(await requireOk(await api.post('/api/suppliers', { data: { name: 'E2E预置供应商' } }), '创建预置供应商'))
}

async function ensureCustomer(api) {
  const customers = await listItems(api, '/api/customers')
  if (customers.items.length > 0) return customers.items[0]
  return unwrapCreated(await requireOk(await api.post('/api/customers', { data: { name: 'E2E预置客户' } }), '创建预置客户'))
}

async function accountName(api, runtime) {
  const accounts = await requireOk(await api.get('/api/accounts'), '读取账本列表')
  const account = accounts.find(item => String(item.id) === String(runtime.account_id))
  return account?.name || '隔离测试公司'
}

/**
 * 确保隔离工作区至少有一张采购单（含入库，给销售预置留出库存）。
 * @returns {Promise<number>} 采购单数量下限（0 或 1）
 */
export async function ensurePurchaseOrder() {
  const runtime = loadIsolatedRuntime()
  const api = await createApi(runtime)
  try {
    const existing = await listItems(api, '/api/purchases', { page_size: 1 })
    if (existing.items.length > 0) return existing.total

    const product = await ensureProduct(api)
    const supplier = await ensureSupplier(api)
    const buyer = await accountName(api, runtime)
    await requireOk(await api.post('/api/invoices/quick', {
      data: {
        invoice_no: `E2E-PUR-${unique()}`,
        direction: 'in',
        invoice_type: 'ordinary',
        amount_with_tax: 10.1,
        tax_amount: 0.1,
        tax_rate: 0.01,
        counterparty_name: supplier.name,
        seller_name: supplier.name,
        buyer_name: buyer,
        issue_date: today(),
        items: [{ product_id: product.id, quantity: 1, unit_price: 10, tax_rate: 0.01 }],
        purchase_order_action: 'auto_create',
        payment_method: 'company',
        notes: 'e2e 预置采购单',
      },
    }), '创建预置采购单')
    return 1
  } finally {
    await api.dispose()
  }
}

/**
 * 确保隔离工作区至少有一张销售单。销售需要库存，先确保存在采购入库。
 * @returns {Promise<number>} 销售单数量下限（0 或 1）
 */
export async function ensureSaleOrder() {
  await ensurePurchaseOrder()
  const runtime = loadIsolatedRuntime()
  const api = await createApi(runtime)
  try {
    const existing = await listItems(api, '/api/sales', { page_size: 1 })
    if (existing.items.length > 0) return existing.total

    const product = await ensureProduct(api)
    const customer = await ensureCustomer(api)
    const seller = await accountName(api, runtime)
    await requireOk(await api.post('/api/invoices/quick', {
      data: {
        invoice_no: `E2E-SAL-${unique()}`,
        direction: 'out',
        invoice_type: 'ordinary',
        amount_with_tax: 10.1,
        tax_amount: 0.1,
        tax_rate: 0.01,
        counterparty_name: customer.name,
        seller_name: seller,
        buyer_name: customer.name,
        issue_date: today(),
        items: [{ product_id: product.id, quantity: 1, unit_price: 10, tax_rate: 0.01 }],
        sale_order_action: 'auto_create',
        notes: 'e2e 预置销售单',
      },
    }), '创建预置销售单')
    return 1
  } finally {
    await api.dispose()
  }
}
