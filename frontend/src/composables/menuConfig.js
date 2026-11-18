// 菜单与路由的唯一清单：侧栏渲染、页内二级导航和路由表都由本文件生成，新增/改名入口只改这里。
// 字段：一级节点 { key, title, path, icon, view?, children? }；叶子 { path, title, desc, icon, view, badge?, adminOnly? }。
// 一级节点没有 children 时，它自己就是一个叶子，必须带 view（路由表按 view 注册组件）。
// 一级节点的 path 是「点进来先看到哪一页」，children 是该组的二级条目（页内导航渲染）。
// 有 children 的一级节点，path 与 children 的 path 必须互不相同（menuConfig.test.js 护栏拦自指）。

export const companyMenu = [
  { key: 'workbench', title: '工作台', path: '/', icon: 'DataAnalysis', view: 'Dashboard' },
  { key: 'inbox', title: '收件箱', path: '/intake', icon: 'FolderChecked', view: 'IntakeInbox', badge: 'intake-pending' },
  {
    key: 'daily', title: '日常记账', path: '/daily', icon: 'Sell',
    children: [
      { path: '/supply-chain', title: '采购入库', desc: '采购记录 · 新建采购 · 无票采购', icon: 'Box', view: 'SupplyChain' },
      { path: '/sales-customers', title: '销售开单', desc: '销售记录 · 新建销售 · 无票销售', icon: 'Sell', view: 'SalesCustomers' },
      { path: '/expense-outlay', title: '费用管理', desc: '费用支出', icon: 'Ticket', view: 'ExpenseOutlay' },
      { path: '/invoices', title: '发票录入', desc: '销项/进项发票录入和查询', icon: 'DocumentChecked', view: 'Invoices' },
      // 专项台账：低频、按项目/资产维度归集，不占日常记账主路径
      { path: '/fixed-assets', title: '固定资产', desc: '资产台账 · 折旧 · 处置', icon: 'OfficeBuilding', view: 'FixedAssets' },
      { path: '/project-cost', title: '项目成本', desc: '归集台账 · 完工结转', icon: 'Box', view: 'ProjectCost' },
    ]
  },
  {
    key: 'funds', title: '资金与对账', path: '/funds', icon: 'Money',
    children: [
      { path: '/funds/transactions', title: '资金流水', desc: '收款 · 付款统一管理', icon: 'Money', view: 'FundTransactions' },
      { path: '/personal-advances', title: '个人垫付', desc: '垫付登记 · 按人欠款', icon: 'Wallet', view: 'PersonalAdvancesPage' },
      { path: '/bank-accounts', title: '银行账户', desc: '各银行账户余额及流水', icon: 'Wallet', view: 'BankAccounts' },
      { path: '/bank-reconcile', title: '银行对账', desc: '对账单导入 · 对账 · 调节表确认', icon: 'Files', view: 'BankReconcile' },
    ]
  },
  {
    key: 'stock', title: '库存与往来', path: '/stock', icon: 'Box',
    children: [
      { path: '/inventory-goods', title: '库存商品', desc: '商品目录 · 库存明细', icon: 'Box', view: 'InventoryGoods' },
      { path: '/partners', title: '伙伴管理', desc: '客户 · 供应商', icon: 'User', view: 'PartnerManagement' },
      { path: '/finance/receivable/aging', title: '往来管理', desc: '对账汇总 · 账龄分析', icon: 'Connection', view: 'AgingReport' },
    ]
  },
  {
    key: 'reports', title: '报表与办税', path: '/reports', icon: 'Document',
    children: [
      { path: '/financial-overview', title: '财务总览', desc: '关键财务指标概览', icon: 'DataBoard', view: 'FinancialOverview' },
      { path: '/financial-reports', title: '资产负债表/利润表', desc: '资产负债表 · 利润表 · 期初余额', icon: 'TrendCharts', view: 'FinancialReports' },
      { path: '/cash-flows', title: '现金流量表', desc: '经营 · 投资 · 筹资现金流', icon: 'TrendCharts', view: 'CashFlow' },
      { path: '/finance/books', title: '会计账簿', desc: '凭证查询 · 试算平衡表', icon: 'Document', view: 'AccountingBooks' },
      { path: '/report-filling', title: '报表填报', desc: '照填清单 · 警告工作台 · 说明草稿', icon: 'EditPen', view: 'ReportFilling' },
      { path: '/period-end-tax', title: '月结与办税', desc: '办税引导 · 税务报表 · 附加税 · 历史证据 · 期末处理', icon: 'DataBoard', view: 'PeriodEndTax' },
      { path: '/tax-payment-register', title: '缴款登记', desc: '缴款登记 · 差异对照（只展示不调平）', icon: 'Money', view: 'TaxPaymentRegister' },
      { path: '/accounting-guide', title: '学财会', desc: '零基础 · 用实际数据讲会计', icon: 'Reading', view: 'AccountingGuide' },
    ]
  },
]

// 管理维护：右上角唯一入口，不进侧栏。key 固定为 'admin'。
// children 的 path 是「旧地址」（T1.3 票在 router 里重定向到 /admin?tab=xxx），
// tab 是它在 /admin 页内的 tab 名。两者必须成对，缺 tab 时页面按 path 猜，属错误配置。
export const adminMenu = {
  key: 'admin', title: '管理维护', path: '/admin', icon: 'Files',
  children: [
    { path: '/account-settings', tab: 'account', title: '账本设置', desc: '名称 · 期初余额 · 期间资格', icon: 'Wallet' },
    { path: '/knowledge-rules', tab: 'rules', title: '规则库', desc: '规则检索 · 覆盖矩阵 · 学习卡', icon: 'Reading' },
    { path: '/logs', tab: 'logs', title: '操作日志', desc: '按账本与时间查询操作记录', icon: 'Document' },
    { path: '/backup', tab: 'backup', title: '数据备份', desc: '生成 · 列表 · 下载（仅管理员）', icon: 'FolderChecked', adminOnly: true },
    { path: '/users', tab: 'users', title: '用户管理', desc: '建号 · 列表 · 重置密码', icon: 'User', adminOnly: true },
  ]
}

export const personalMenu = [
  { key: 'personal', title: '流水账', path: '/personal', desc: '个人账本收支记录', icon: 'Wallet', view: 'Personal' },
]

// 展平为一维叶子数组（路由表生成、单测、徽标定位都用它）。
// 一级节点没有 children 时，它自己就是一个叶子。
export function flattenMenuEntries(menu) {
  return menu.flatMap(item => item.children ?? [item])
}

// 当前路径属于哪个一级入口：取最长前缀命中的那个（与 utils/menuActive 同语义）
export function sectionOfPath(path, menu = companyMenu) {
  let best = null
  for (const section of menu) {
    const paths = section.children ? section.children.map(ch => ch.path) : [section.path]
    for (const p of paths) {
      if (p === path || (p !== '/' && path.startsWith(p + '/'))) {
        if (!best || p.length > best.matchLength) best = { section, matchLength: p.length }
      }
    }
    if (section.path === path && !best) best = { section, matchLength: section.path.length }
  }
  return best ? best.section : null
}

export function findSection(key) {
  return [...companyMenu, adminMenu].find(item => item.key === key) ?? null
}

// 按登录角色过滤：adminOnly 条目仅管理员可见，过滤后空分组整个去掉。
// 路由表不随之收口——非 admin 直达受限页面时由后端 403 把关。
export function filterMenuByRole(menu, role) {
  if (role === 'admin') return menu
  return menu
    .filter(item => !item.adminOnly)
    .map(item => item.children
      ? { ...item, children: item.children.filter(ch => !ch.adminOnly) }
      : item)
    .filter(item => !item.children || item.children.length > 0)
}
