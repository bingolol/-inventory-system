import { todoActionLabel } from './todoActions'

// 只翻译接口已声明的类型；原始标题、原因与来源始终保留在明细中。
const TODO_COPY = {
  missing_facts: ['业务资料', n => `有 ${n} 份资料还没填完整`, '继续填写后，才能完成记账。', '继续填写'],
  unposted: ['资料记账', n => `有 ${n} 份资料尚未记账`, '查看记账内容，确认后再入账。', '去记账'],
  unposted_advance: ['个人垫付', n => `有 ${n} 笔垫付款尚未登记`, '确认垫付人和金额后，完成登记。', '去登记'],
  suspended_order: ['业务单据', n => `有 ${n} 张单据需要确认`, '核对单据内容后，继续办理。', '去确认'],
  unreconciled: ['银行流水', n => `有 ${n} 项流水需要核对`, '将银行记录与账内记录逐项核对。', '去核对'],
  suspicious_inventory: ['库存', n => `有 ${n} 项库存来源需要核对`, '请查看商品的入库依据。', '去核对'],
  declared_unpaid: ['税款缴纳', n => `有 ${n} 项已申报税款需要核对缴款`, '查看是否已经缴税，并补充缴款凭据。', '核对缴税'],
  pending_payment: ['税款缴纳', n => `有 ${n} 项缴税记录需要确认`, '核对实际缴款情况。', '去确认'],
  missing_receipt: ['报表报送', n => `有 ${n} 项报送凭据需要补充`, '补充报送后的回执或办理凭据。', '补充凭据'],
  pending_certification: ['发票', n => `有 ${n} 项发票勾选情况需要核对`, '查看原始发票和勾选记录。', '去核对'],
  invoice_discrepancy: ['发票', n => `有 ${n} 项发票金额需要核对`, '原始金额与账内记录存在差异。', '查看差额'],
  historical_difference: ['历史记录', n => `有 ${n} 项历史金额需要核对`, '查看两边金额及差额来源。', '查看差额'],
  missing_depreciation: ['固定资产', n => `有 ${n} 项资产折旧需要处理`, '核对资产情况后，再进行折旧计提。', '去处理'],
  taxpayer_identity: ['办税资料', n => `有 ${n} 项纳税身份资料需要补充`, '按实际生效日期补充资料。', '继续填写'],
  reversed_expense_payment: ['费用付款', n => `有 ${n} 笔已冲红费用的付款需要核对`, '费用已冲红但付款仍有效，请核对后冲红付款或登记实际退款。', '核对付款'],
}

export function groupWorkbenchTodos(items) {
  const groups = new Map()
  for (const item of items) {
    if (item.status === 'deferred') continue
    if (!groups.has(item.kind)) groups.set(item.kind, [])
    groups.get(item.kind).push(item)
  }
  return [...groups].map(([kind, rows]) => {
    const copy = TODO_COPY[kind]
    return {
      key: kind, items: rows,
      label: copy ? copy[0] : '待处理业务',
      title: copy ? copy[1](rows.length) : `有 ${rows.length} 项业务需要处理`,
      description: copy ? copy[2] : '查看原始记录后，继续处理。',
      action: copy ? copy[3] : todoActionLabel(kind),
      overdue: rows.filter(row => row.deadline.status === 'confirmed' && row.deadline.overdue).length,
      failed: rows.filter(row => row.status === 'execution_failed').length,
      changed: rows.some(row => row.decision_stale),
    }
  })
}

export function factTaskCopy(item) {
  if (item.conflict) return { label: '记录核对', title: '同一笔业务的记录不一致', description: '请查看两边的依据，核对后再确认。' }
  const copy = {
    labor_engagement: ['人工费用', '有一笔人工费需要你确认', '还需要确认这笔费用对应的用工方式。'],
    usage: ['商品领用', '有一条领用记录需要你确认', '请核对商品是留在公司，还是已经领用。'],
    reimbursement: ['个人垫付', '有一笔垫付款需要你确认', '请核对这笔垫付款是否已经报销。'],
  }[item.fact_kind]
  return copy ? { label: copy[0], title: copy[1], description: copy[2] }
    : { label: '业务记录', title: '有一条业务记录需要你确认', description: '请查看原始记录和依据。' }
}
