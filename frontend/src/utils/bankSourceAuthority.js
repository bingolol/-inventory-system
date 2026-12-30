/** 银行流水来源及操作能力只消费服务端权威对象，旧入口字段不得代替授权。 */
const STATUS_LABELS = {
  unclaimed: '未认领', bank_entry: '已确认银行性质', linked_document: '来自原业务单据',
  unallocated_repayment: '待分配偿还款', reversed: '已冲红', reversal: '反向流水',
  conflict: '来源冲突，待核对', unknown: '来源待核对'
}
const ENTITY_LINKS = {
  receipt: { label: '收款单', route: '/funds/transactions', tab: 'receipt', direct: true },
  payment: { label: '付款单', route: '/funds/transactions', tab: 'payment', direct: true },
  sale_order: { label: '销售单', route: '/sales-customers' },
  purchase_order: { label: '采购单', route: '/supply-chain', tab: 'purchases', order: true },
  personal_advance_repayment: { label: '垫付款偿还单', route: '/personal-advances' },
  personal_advance: { label: '个人垫付单', route: '/personal-advances' },
  fixed_asset_disposal: { label: '固定资产处置', route: '/fixed-assets' },
  intangible_asset_disposal: { label: '无形资产处置' },
  opening_balance: { label: '期初余额', route: '/financial-reports', tab: 'opening-balance' },
  bank_entry: { label: '银行流水' },
}
const REASONS = {
  PERIOD_CLOSED: '受影响月份已结账',
  BANK_TRANSACTION_ALREADY_LINKED: '流水已有归属，请去原单处理',
  BANK_TRANSACTION_REVERSED: '原流水已冲红',
  BANK_TRANSACTION_DIRECTION_MISMATCH: '流水方向不适用',
  BANK_TRANSACTION_NOT_OUTFLOW: '该流水不是支出',
  DATA_INTEGRITY_ERROR: '来源事实异常，需核对',
  TRUTH_SOURCE_FIELD_MISSING: '来源事实缺失，需核对',
  VALIDATION_ERROR: '暂不能办理，请核对原单'
}
function validRef(value) {
  return value && typeof value.entity_type === 'string' && Number.isInteger(value.entity_id) && value.entity_id > 0
}
function authoritative(row) {
  const source = row?.source_authority
  return source && Object.hasOwn(STATUS_LABELS, source.status) ? source : null
}
export function bankActionAllowed(row, action) {
  const source = authoritative(row)
  // No authority or conflict means no new money-affecting actions.
  if (!source || source.status === 'unknown' || source.status === 'conflict') return false
  return source.actions?.[action]?.allowed === true
}
export function sourceStatus(row) {
  const source = authoritative(row)
  return source ? STATUS_LABELS[source.status] : '缺少来源能力，暂不可办理'
}
export function sourceReason(row) {
  const source = authoritative(row)
  if (!source) return '未取得后端来源能力；请重新读取或升级系统'
  const denied = Object.values(source.actions || {}).find(action => action?.allowed === false && action.reason_code === 'PERIOD_CLOSED')
  if (denied) return REASONS[denied.reason_code] + (denied.period ? '（' + denied.period + '）' : '')
  if (source.status === 'conflict' || source.status === 'unknown') return '需核对真实原单，不能认领或冲红'
  if (source.status === 'linked_document' || source.status === 'unallocated_repayment') return '请在原业务办理撤销或分配'
  if (source.status === 'reversed' || source.status === 'reversal') return '不可再冲红，请查看原流水与凭证'
  return ''
}
export function sourceLinks(row, scope={}) {
  const source = authoritative(row)
  if (!source) return []
  const links = []
  for (const item of Array.isArray(source.source_refs) ? source.source_refs : []) {
    if (!validRef(item)) continue
    const entry = ENTITY_LINKS[item.entity_type]
    const label = (entry?.label || '原业务') + ' #' + item.entity_id
    let to = null
    if (entry?.route) {
      const query = {}
      if (entry.tab) query.tab = entry.tab
      if (entry.direct) Object.assign(query, { source_id: String(item.entity_id), ...scope })
      if (entry.order) query.order = String(item.entity_id)
      to = { path: entry.route, query }
    }
    links.push({ key: item.entity_type + ':' + item.entity_id, label, to })
  }
  if (Number.isInteger(source.voucher_id) && source.voucher_id > 0) {
    links.push({ key: 'voucher:' + source.voucher_id, label: '查看原凭证 #' + source.voucher_id,
      to: { path: '/finance/books', query: { tab: 'journal', move_id: String(source.voucher_id) } } })
  }
  for (const [field, label] of [['original_transaction_id', '原银行流水'], ['reversal_transaction_id', '反向银行流水']]) {
    const id = source[field]
    if (Number.isInteger(id) && id > 0 && id !== row.id) {
      links.push({ key: field + ':' + id, label: label + ' #' + id, to: null })
    }
  }
  return links
}
