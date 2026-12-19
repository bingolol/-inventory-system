import { describe, expect, it } from 'vitest'
import { confirmationCardCopy } from '../../src/utils/confirmationCardCopy'

const command = { kind: 'command', command_name: 'CreateNoInvoiceSaleWithReceipt' }

describe('confirmationCardCopy', () => {
  it('按已核验摘要逐行展示金额、同名对象标识及不同业务日期', () => {
    const result = confirmationCardCopy({ ...command, summary: '账本「工坊甲」：无票销售，含税全款 177.00 元；客户「李记，实业」(#12)，销售日 2026-12-15、到账日 2026-12-16，到账「经营微信」(#3)；填入税率 1%；明细（数量×含税单价）：「材料」#12：1×177元' })
    expect(result.facts).toEqual([
      { label: '实收金额（含税）', value: '¥177.00', amount: true },
      { label: '入账账本', value: '工坊甲' },
      { label: '客户', value: '李记，实业', id: '12' },
      { label: '到账账户', value: '经营微信', id: '3' },
      { label: '销售日期', value: '2026-12-15' },
      { label: '到账日期', value: '2026-12-16' },
    ])
    expect(result.details).toEqual(['填入税率 1%', '明细（数量×含税单价）：「材料」#12：1×177元'])
  })

  it('非标准形状保留原文，不猜测金额、账本或日期', () => {
    expect(confirmationCardCopy({ ...command, summary: '旧版摘要：金额未知' })).toBeNull()
    expect(confirmationCardCopy({ kind: 'http', summary: '原有 HTTP 操作说明' })).toBeNull()
  })
})
