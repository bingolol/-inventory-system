// 菜单与路由的唯一清单：侧栏渲染和路由表都由本文件生成，新增/改名入口只改这里。
// 字段：path 路由路径；title 菜单名，同时是页内标题/浏览器标签标题的唯一文案来源；
// desc 顶栏副标题；icon 图标名（渲染映射见 constants/menuIcons.js）；
// view 视图文件名（src/views/ 下的文件名，不含 .vue）；badge 徽标数据源标识（可选）。
//
// group 节点：{ title, icon, children }，children 为菜单叶子；
// 叶子节点：{ path, title, desc, icon, view, badge? }。
// 分组顺序即使用频率与工作收口顺序：日常业务 → 报表与税务 → 财务核算 → 基础数据 → 系统管理（bigboss 2026-10-25 定案）。

export const companyMenu = [
  { path: '/', title: '仪表盘', desc: '快速导航到各功能模块', icon: 'DataAnalysis', view: 'Dashboard' },
  {
    title: '业务处理', icon: 'Sell',
    children: [
      { path: '/intake', title: '资料收件箱', desc: '上传原件 · 补全票面 · 确认入账', icon: 'FolderChecked', view: 'IntakeInbox', badge: 'intake-pending' },
      { path: '/invoices', title: '发票录入', desc: '销项/进项发票录入和查询', icon: 'DocumentChecked', view: 'Invoices' },
      { path: '/sales-customers', title: '销售开单', desc: '创建和管理销售订单', icon: 'Sell', view: 'SalesCustomers' },
      { path: '/supply-chain', title: '采购入库', desc: '采购 · 库存 · 供应商 · 商品', icon: 'Box', view: 'SupplyChain' },
      { path: '/funds/transactions', title: '资金流水', desc: '收款 · 付款统一管理', icon: 'Money', view: 'FundTransactions' },
    ]
  },
  {
    title: '报表与税务', icon: 'Document',
    children: [
      { path: '/financial-reports', title: '资产负债表/利润表', desc: '资产负债表 · 利润表 · 期初余额', icon: 'TrendCharts', view: 'FinancialReports' },
      { path: '/cash-flows', title: '现金流量表', desc: '经营活动 · 投资活动 · 筹资活动现金流', icon: 'TrendCharts', view: 'CashFlow' },
      { path: '/report-filling', title: '报表填报', desc: '照填清单 · 警告工作台 · 说明草稿', icon: 'EditPen', view: 'ReportFilling' },
      { path: '/knowledge-rules', title: '规则库', desc: '规则检索 · 覆盖矩阵 · 学习卡', icon: 'Reading', view: 'KnowledgeRules' },
      { path: '/period-end-tax', title: '期末税务', desc: '税务报表 · 期末处理', icon: 'DataBoard', view: 'PeriodEndTax' },
      { path: '/tax-payment-register', title: '税务缴款登记', desc: '缴款登记 · 差异对照（只展示不调平）', icon: 'Money', view: 'TaxPaymentRegister' },
    ]
  },
  {
    title: '财务核算', icon: 'Wallet',
    children: [
      { path: '/financial-overview', title: '财务总览', desc: '关键财务指标概览', icon: 'DataBoard', view: 'FinancialOverview' },
      { path: '/expense-outlay', title: '费用管理', desc: '费用管理 · 个人垫付', icon: 'Ticket', view: 'ExpenseOutlay' },
      { path: '/fixed-assets', title: '固定资产', desc: '资产台账 · 折旧 · 处置', icon: 'OfficeBuilding', view: 'FixedAssets' },
      { path: '/project-cost', title: '项目成本', desc: '归集台账 · 已结转/未结转 · 完工结转', icon: 'Box', view: 'ProjectCost' },
      { path: '/bank-accounts', title: '银行账户', desc: '管理各银行账户余额及流水，由业务自动生成', icon: 'Wallet', view: 'BankAccounts' },
      { path: '/bank-reconcile', title: '银行对账', desc: '银行对账单导入、对账、调节表确认', icon: 'Files', view: 'BankReconcile' },
      { path: '/finance/receivable/aging', title: '往来管理', desc: '对账汇总 · 账龄分析', icon: 'Connection', view: 'AgingReport' },
      { path: '/finance/books', title: '会计账簿', desc: '凭证查询 · 试算平衡表', icon: 'Document', view: 'AccountingBooks' },
      { path: '/accounting-guide', title: '会计规则指引', desc: '零基础 · 用实际数据讲会计', icon: 'Document', view: 'AccountingGuide' },
    ]
  },
  {
    title: '基础数据', icon: 'Files',
    children: [
      { path: '/partners', title: '伙伴管理', desc: '客户 · 供应商', icon: 'User', view: 'PartnerManagement' },
      { path: '/inventory-goods', title: '库存商品', desc: '商品目录 · 库存明细', icon: 'Box', view: 'InventoryGoods' },
    ]
  },
  {
    title: '系统管理', icon: 'Document',
    children: [
      { path: '/logs', title: '操作日志', desc: '查看系统所有操作记录', icon: 'Document', view: 'Logs' },
      { path: '/backup', title: '数据备份', desc: '备份和恢复系统数据', icon: 'FolderChecked', view: 'Backup' },
      { path: '/users', title: '用户管理', desc: '管理员建号 · 用户列表', icon: 'User', view: 'UsersManage', adminOnly: true },
    ]
  },
]

export const personalMenu = [
  { path: '/personal', title: '流水账', desc: '个人账本收支记录', icon: 'Wallet', view: 'Personal' },
  { path: '/logs', title: '操作日志', desc: '查看系统所有操作记录', icon: 'Document', view: 'Logs' },
  { path: '/backup', title: '数据备份', desc: '备份和恢复系统数据', icon: 'FolderChecked', view: 'Backup' },
]

// 展平为一维叶子数组（路由表生成、单测、徽标定位都用它）
export function flattenMenuEntries(menu) {
  return menu.flatMap(item => item.children ?? [item])
}

// 按登录角色过滤菜单：adminOnly 入口仅管理员可见，过滤后空分组整个去掉。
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
