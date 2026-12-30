import { describe, it, expect, vi, beforeEach } from 'vitest'

vi.mock('element-plus', () => ({
  ElMessage: { error: vi.fn(), success: vi.fn(), warning: vi.fn() },
  ElMessageBox: { confirm: vi.fn() },
}))
vi.mock('../../src/api/finance', () => ({
  default: { monthClose: vi.fn() },
}))

import { ElMessageBox } from 'element-plus'
import financeApi from '../../src/api/finance'
import {
  runMonthClose, monthCloseResultMessage, MONTH_CLOSE_CANCELLED,
} from '../../src/utils/monthClose'

function confirmRequired(overrides = {}) {
  const unclosed_projects = {
    items: [{ project_id: 1, project_name: '监控改造', entry_count: 2, unclosed_amount: 2087.00 }],
    total_unclosed: 2087.00,
    production_cost_balance: 2087.00,
    warnings: [],
    ...overrides,
  }
  return {
    response: {
      status: 409,
      data: {
        error: {
          code: 'MONTH_END_CONFIRM_REQUIRED',
          message: '月结 2026-06 不可逆',
          action: 'user_confirm',
          action_data: {},
          data: {
            period: '2026-06',
            require_confirm: true,
            user_message: '存在未结转项目成本',
            unclosed_projects,
          },
          ai_instruction: '',
        },
      },
    },
  }
}

function confirmText() {
  const message = ElMessageBox.confirm.mock.calls[0][0]
  return typeof message === 'string' ? message : (message.children || '')
}

describe('月结未结转项目成本确认链', () => {
  beforeEach(() => vi.resetAllMocks())

  it('正常路径只发一次，且默认带 require_confirm=true', async () => {
    financeApi.monthClose.mockResolvedValue({ status: 'ok' })
    const result = await runMonthClose('2026-06')

    expect(result).toEqual({ status: 'ok' })
    expect(financeApi.monthClose).toHaveBeenCalledTimes(1)
    expect(financeApi.monthClose).toHaveBeenCalledWith('2026-06')
    expect(ElMessageBox.confirm).not.toHaveBeenCalled()
  })

  it('409 时展示金额与利润影响，针对该项确认后才重发 false', async () => {
    financeApi.monthClose
      .mockRejectedValueOnce(confirmRequired())
      .mockResolvedValueOnce({ status: 'ok' })
    ElMessageBox.confirm.mockResolvedValue('confirm')

    const result = await runMonthClose('2026-06')

    expect(result).toEqual({ status: 'ok' })
    expect(ElMessageBox.confirm).toHaveBeenCalledTimes(1)
    const text = confirmText()
    expect(text).toContain('监控改造')
    expect(text).toContain('2,087.00')
    expect(text).toContain('利润影响')
    expect(text).toContain('当期利润未包含这笔成本')
    expect(text).toContain('后端仍会重新校验')
    expect(financeApi.monthClose).toHaveBeenNthCalledWith(1, '2026-06')
    expect(financeApi.monthClose).toHaveBeenNthCalledWith(2, '2026-06', { requireConfirm: false })
  })

  it('实际原期、原账scope在二次确认时变化，不重新提交', async () => {
    let current=true
    financeApi.monthClose.mockRejectedValueOnce(confirmRequired())
    ElMessageBox.confirm.mockImplementation(async()=>{current=false;return 'confirm'})
    const done=await runMonthClose('2026-06',{scope:{_boundLedgerUid:'a'.repeat(32)},isCurrent:()=>current})
    expect(done).toBe(MONTH_CLOSE_CANCELLED)
    expect(financeApi.monthClose).toHaveBeenCalledTimes(1)
  })
  it('明确强制原结转facts在项目成本二次确认保持原ID，只改变确认位', async () => {
    financeApi.monthClose.mockRejectedValueOnce(confirmRequired()).mockResolvedValueOnce({status:'ok'})
    ElMessageBox.confirm.mockResolvedValue('confirm')
    const options={force:true,reason:'合成真实依据',expectedPeriodId:3,expectedCloseMoveIds:[10,12],scope:{_boundLedgerUid:'a'.repeat(32)},isCurrent:()=>true}
    await runMonthClose('2026-06',options)
    expect(financeApi.monthClose).toHaveBeenNthCalledWith(1,'2026-06',{...options,requireConfirm:true})
    expect(financeApi.monthClose).toHaveBeenNthCalledWith(2,'2026-06',{...options,requireConfirm:false})
  })

  it('用户取消确认时不重发，也不冒充成功', async () => {
    financeApi.monthClose.mockRejectedValueOnce(confirmRequired())
    ElMessageBox.confirm.mockRejectedValue(new Error('cancel'))

    const result = await runMonthClose('2026-06')

    expect(result).toBe(MONTH_CLOSE_CANCELLED)
    expect(financeApi.monthClose).toHaveBeenCalledTimes(1)
  })

  it('其它错误原样抛给调用方走 handleError，不弹确认框', async () => {
    const other = {
      response: {
        status: 409,
        data: {
          error: {
            code: 'INCOME_TAX_QUALIFICATION_PENDING',
            message: '小微资格待核',
            action: 'user_input',
            data: {},
          },
        },
      },
    }
    financeApi.monthClose.mockRejectedValueOnce(other)

    await expect(runMonthClose('2026-06')).rejects.toBe(other)
    expect(ElMessageBox.confirm).not.toHaveBeenCalled()
    expect(financeApi.monthClose).toHaveBeenCalledTimes(1)
  })

  it('金额缺失时如实说未提供，不显示成 0', async () => {
    financeApi.monthClose
      .mockRejectedValueOnce(confirmRequired({ total_unclosed: undefined, production_cost_balance: undefined }))
      .mockResolvedValueOnce({ status: 'ok' })
    ElMessageBox.confirm.mockResolvedValue('confirm')

    await runMonthClose('2026-06')

    const text = confirmText()
    expect(text).toContain('金额未提供')
    expect(text).not.toContain('合计未结转：¥0.00')
  })
})

describe('月结执行结果提示与期间状态一致', () => {
  it('响应确认期间已关闭才提示月结完成', () => {
    const notice = monthCloseResultMessage('2026-06', {
      status: 'ok',
      closed_state: { closed: true, label: '已月结' },
    })

    expect(notice.type).toBe('success')
    expect(notice.text).toContain('2026-06 月结完成')
    expect(notice.text).toContain('已月结')
  })

  it('执行成功但期间未关闭时不得提示完成', () => {
    const notice = monthCloseResultMessage('2026-06', {
      status: 'ok',
      closed_state: { closed: false, label: '未月结' },
    })

    expect(notice.type).toBe('warning')
    expect(notice.text).not.toContain('月结完成')
    expect(notice.text).toContain('未月结')
  })

  it('响应缺少期间状态时也不得冒充完成', () => {
    const notice = monthCloseResultMessage('2026-06', { status: 'ok' })

    expect(notice.type).toBe('warning')
    expect(notice.text).not.toContain('月结完成')
  })
})
