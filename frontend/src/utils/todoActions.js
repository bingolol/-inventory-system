// 待办 kind → 主按钮文案。文案写"用户下一步做什么"，不写模块名。
// 后端新增 kind 时这里必须同步，否则 todoActionLabel 会退回「去核对」并在单测里报错。
export const TODO_ACTION_LABELS = {
  missing_facts: '补齐资料',
  unposted: '查看入账预演',
  unposted_advance: '登记垫付单',
  suspicious_inventory: '核对库存来源',
  declared_unpaid: '核对缴税',
  missing_depreciation: '计提折旧',
  unreconciled: '核对流水',
  pending_certification: '核对勾选',
  historical_difference: '查看差异',
  missing_receipt: '登记报送凭据',
  pending_payment: '核对实缴',
  suspended_order: '确认单据',
  invoice_discrepancy: '处理差额',
  taxpayer_identity: '补录身份',
  reversed_expense_payment: '核对付款',
}

export function todoActionLabel(kind) {
  return TODO_ACTION_LABELS[kind] || '去核对'
}
