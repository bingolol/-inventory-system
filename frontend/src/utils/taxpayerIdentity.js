/**
 * 纳税人身份显示映射（三态）。
 *
 * 身份列值只有 general / small_scale 是申报身份（backend/enums.py TaxpayerType；
 * small_micro 是所得税优惠资格，不是申报身份）。列值缺失、未加载或不是这两者
 * 之一（迁移账本未补录、账本信息未就绪）一律显示「身份待核实」——未知不折算
 * 成具体身份，与「空不是 0」同一红线。
 */
export function taxpayerIdentityLabel(taxpayerType) {
  if (taxpayerType === 'general') return '一般纳税人'
  if (taxpayerType === 'small_scale') return '小规模纳税人'
  return '身份待核实'
}
