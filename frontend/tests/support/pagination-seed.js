import { loadIsolatedRuntime } from './isolated-runtime.js'
import { createIsolatedApi } from './isolated-api.js'

/**
 * 分页用例的行数前提：隔离工作区每类主数据只有 0~1 行，10 条/页时永远点不出第 2 页，
 * 7 条分页用例长期被 test.skip 跳过 —— 分页路径在 e2e 里其实没有覆盖。
 *
 * 为什么建在环境里而不是用例里：已入账的采购/销售单删不掉。HTTP 实测
 * DELETE /api/purchases/{id} 返回 403 READONLY_DATA「单据已锁定，请走 cancel」，
 * 这是保留审计轨迹的系统不变量，所以「自建自清」对单据类不成立，只能一次建进环境、留在那里。
 * 按域跑会有多次 globalSetup，靠总数检查保持幂等，第二次起只做几次列表读取。
 *
 * 个人收支不在这份种子里：personal.spec 的 beforeEach 会清空个人账本的全部流水，
 * 环境级种子必被抹掉，那一条分页用例只能在用例内自己造数。
 */

// 10 条/页是各列表的最小档位，没有更小的一档，所以第 2 页至少需要 11 行
const MIN_ROWS = 11

const today = () => {
  const now = new Date()
  const pad = value => String(value).padStart(2, '0')
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`
}

async function requireOk(response, label) {
  if (!response.ok()) {
    throw new Error(`${label}失败：${response.status()} ${await response.text()}`)
  }
  return response.json()
}

async function listPage(api, pathname) {
  return requireOk(await api.get(pathname, { params: { page: 1, page_size: 1 } }), `读取 ${pathname}`)
}

/**
 * 把某类列表补到 min 行。
 * countPathname 用来决定"够不够"——商品按库存接口计数，
 * 因为库存明细只列 track_inventory 商品，按商品接口计数会高估。
 */
async function fillList(api, { label, pathname, min = MIN_ROWS, build, countPathname = pathname }) {
  const existing = await listPage(api, countPathname)
  for (let index = existing.total; index < min; index += 1) {
    await requireOk(await api.post(pathname, { data: build(index + 1) }), `创建${label}`)
  }
}

/** 补足采购/销售单：走与界面新建同一接口，一单一个商品，好让每件商品都有库存。 */
async function fillOrders(api, { label, direction, actionKey, counterpartyName, accountName, productIds, min = MIN_ROWS }) {
  const pathname = direction === 'in' ? '/api/purchases' : '/api/sales'
  const existing = await listPage(api, pathname)
  for (let index = existing.total; index < min; index += 1) {
    const ordinal = index + 1
    const productId = productIds[ordinal % productIds.length]
    // 采购入 10 件、销售出 1 件：11 张采购后每件商品都有余量，销售不会撞无库存
    const quantity = direction === 'in' ? 10 : 1
    const amountWithoutTax = quantity * 10
    // 金额两位定形：10 * 1.01 在浮点下是 10.099999999999998，会被后端「金额小数位不超过 12 位」打回
    const amountWithTax = Number((amountWithoutTax * 1.01).toFixed(2))
    await requireOk(await api.post('/api/invoices/quick', {
      data: {
        invoice_no: `E2E-PAGE-${direction.toUpperCase()}-${ordinal}`,
        direction,
        invoice_type: 'ordinary',
        is_red_invoice: false,
        amount_with_tax: amountWithTax,
        tax_amount: Number((amountWithoutTax * 0.01).toFixed(2)),
        tax_rate: 0.01,
        counterparty_name: counterpartyName,
        seller_name: direction === 'in' ? counterpartyName : accountName,
        buyer_name: direction === 'in' ? accountName : counterpartyName,
        issue_date: today(),
        business_date: today(),
        items: [{ product_id: productId, quantity, unit_price: 10, tax_rate: 0.01 }],
        [actionKey]: 'auto_create',
        ...(direction === 'in' ? { purpose: 'resale' } : {}),
        payment_method: 'company',
        notes: 'e2e 分页预置',
      },
    }), `创建分页预置${label}`)
  }
}

/**
 * 把隔离工作区的商品、库存、供应商、客户、采购、销售六类列表都补到能翻页。
 * 在 globalSetup 里调用；重复调用是幂等的（按域跑会多次进入，第二次起只做列表读取）。
 */
export async function ensurePaginationRows() {
  const runtime = loadIsolatedRuntime()
  const api = await createIsolatedApi(runtime, '分页预置')
  try {
    await fillList(api, {
      label: '分页预置商品',
      pathname: '/api/products',
      // 按库存接口计数：一条补足同时喂饱「商品」和「库存明细」两条分页用例
      countPathname: '/api/inventory',
      build: ordinal => ({
        name: `E2E分页商品${ordinal}`,
        sku: `E2E-PAGE-P${ordinal}`,
        unit: '个',
        track_inventory: true,
        purchase_price: 10,
        sale_price: 20,
        min_stock: 0,
        initial_stock: 0,
      }),
    })
    await fillList(api, {
      label: '分页预置供应商',
      pathname: '/api/suppliers',
      build: ordinal => ({ name: `E2E分页供应商${ordinal}`, confirm_duplicate_name: false }),
    })
    await fillList(api, {
      label: '分页预置客户',
      pathname: '/api/customers',
      build: ordinal => ({ name: `E2E分页客户${ordinal}`, confirm_duplicate_name: false }),
    })

    // 采购/销售复用上面补足的商品与往来单位，先取 id 再建单
    const products = await requireOk(await api.get('/api/products', { params: { page: 1, page_size: 100 } }), '读取分页预置商品')
    const productIds = products.items.map(item => item.id)
    if (productIds.length < MIN_ROWS) {
      throw new Error(`分页预置商品不足 ${MIN_ROWS} 件，实际 ${productIds.length}，单据无法一单一个商品`)
    }
    const suppliers = await requireOk(await api.get('/api/suppliers', { params: { page: 1, page_size: 100 } }), '读取分页预置供应商')
    const customers = await requireOk(await api.get('/api/customers', { params: { page: 1, page_size: 100 } }), '读取分页预置客户')
    const accounts = await requireOk(await api.get('/api/accounts'), '读取账本列表')
    const accountName = (accounts.find(item => String(item.id) === String(runtime.account_id)) || {}).name || '隔离测试公司'

    await fillOrders(api, {
      label: '采购单',
      direction: 'in',
      actionKey: 'purchase_order_action',
      counterpartyName: suppliers.items[0].name,
      accountName,
      productIds,
    })
    await fillOrders(api, {
      label: '销售单',
      direction: 'out',
      actionKey: 'sale_order_action',
      counterpartyName: customers.items[0].name,
      accountName,
      productIds,
    })
  } finally {
    await api.dispose()
  }
}
