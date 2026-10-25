// 菜单与路由的唯一清单：侧栏渲染和路由表都由本文件生成，新增/改名入口只改这里。
// 字段：path 路由路径；title 菜单名（唯一文案来源）；desc 顶栏副标题；icon Element Plus 图标名；
// view 视图文件名（src/views/ 下的文件名，不含 .vue）；routeTitle 是历史遗留的页内标题覆盖，
// 与 title 不一致时才写，文案统一后应逐个删除。
//
// group 节点：{ title, icon, children }，children 为菜单叶子；
// 叶子节点：{ path, title, desc, icon, view, routeTitle? }。

export const companyMenu = [
  { path: '/', title: '仪表盘', desc: '快速导航到各功能模块', icon: 'DataAnalysis', view: 'Dashboard' },
  {
    title: '基础数据', icon: 'Files',
    children: [
      { path: '/partners', title: '伙伴管理', desc: '客户 · 供应商', icon: 'User', view: 'PartnerManagement' },
      { path: '/inventory-goods', title: '库存商品', desc: '商品目录 · 库存明细', icon: 'Box', view: 'InventoryGoods' },
    ]
  },
  {
    title: '业务处理', icon: 'Sell',
    children: [
      { path: '/sales-customers', title: '销售开单', routeTitle: '销售管理', desc: '创建和管理销售订单', icon: 'Sell', view: 'SalesCustomers' },
      { path: '/supply-chain', title: '采购入库', routeTitle: '供应链管理', desc: '采购 · 库存 · 供应商 · 商品', icon: 'Box', view: 'SupplyChain' },
      { path: '/intake', title: '资料收件箱', desc: '上传原件 · 补全票面 · 确认入账', icon: 'FolderChecked', view: 'IntakeInbox' },
      { path: '/invoices', title: '发票录入', routeTitle: '发票管理', desc: '销项/进项发票录入和查询', icon: 'DocumentChecked', view: 'Invoices' },
      { path: '/funds/transactions', title: '资金流水', desc: '收款 · 付款统一管理', icon: 'Money', view: 'FundTransactions' },
    ]
  },
  {
    title: '财务核算', icon: 'Wallet',
    children: [
      { path: '/financial-overview', title: '财务总览', desc: '关键财务指标概览', icon: 'DataBoard', view: 'FinancialOverview' },
      { path: '/expense-outlay', title: '费用管理', routeTitle: '费用支出', desc: '费用管理 · 个人垫付', icon: 'Ticket', view: 'ExpenseOutlay' },
      { path: '/fixed-assets', title: '固定资产', desc: '资产台账 · 折旧 · 处置', icon: 'OfficeBuilding', view: 'FixedAssets' },
      { path: '/bank-accounts', title: '银行账户', desc: '管理各银行账户余额及流水，由业务自动生成', icon: 'Wallet', view: 'BankAccounts' },
      { path: '/bank-reconcile', title: '银行对账', desc: '银行对账单导入、对账、调节表确认', icon: 'Files', view: 'BankReconcile' },
      { path: '/finance/receivable/aging', title: '往来管理', desc: '对账汇总 · 账龄分析', icon: 'Connection', view: 'AgingReport' },
    ]
  },
  {
    title: '财务报表', icon: 'Document',
    children: [
      { path: '/financial-reports', title: '资产负债表/利润表', desc: '资产负债表 · 利润表 · 期初余额', icon: 'TrendCharts', view: 'FinancialReports' },
      { path: '/cash-flows', title: '现金流量表', desc: '经营活动 · 投资活动 · 筹资活动现金流', icon: 'TrendCharts', view: 'CashFlow' },
      { path: '/finance/books', title: '会计账簿', desc: '凭证查询 · 试算平衡表', icon: 'Document', view: 'AccountingBooks' },
      { path: '/accounting-guide', title: '会计规则指引', desc: '零基础 · 用实际数据讲会计', icon: 'Document', view: 'AccountingGuide' },
    ]
  },
  {
    title: '期末处理', icon: 'Calendar',
    children: [
      { path: '/period-end-tax', title: '期末税务', desc: '税务报表 · 期末处理', icon: 'DataBoard', view: 'PeriodEndTax' },
    ]
  },
  {
    title: '系统管理', icon: 'Document',
    children: [
      { path: '/logs', title: '操作日志', desc: '查看系统所有操作记录', icon: 'Document', view: 'Logs' },
      { path: '/backup', title: '数据备份', desc: '备份和恢复系统数据', icon: 'FolderChecked', view: 'Backup' },
    ]
  },
]

export const personalMenu = [
  { path: '/personal', title: '流水账', routeTitle: '个人流水', desc: '个人账本收支记录', icon: 'Wallet', view: 'Personal' },
  { path: '/logs', title: '操作日志', desc: '查看系统所有操作记录', icon: 'Document', view: 'Logs' },
  { path: '/backup', title: '数据备份', desc: '备份和恢复系统数据', icon: 'FolderChecked', view: 'Backup' },
]

// 展平为一维叶子数组（路由表生成、单测、徽标定位都用它）
export function flattenMenuEntries(menu) {
  return menu.flatMap(item => item.children ?? [item])
}
