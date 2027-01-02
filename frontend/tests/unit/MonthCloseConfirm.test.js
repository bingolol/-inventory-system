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

function receipt(period='2026-06',overrides={}){
  return {status:'ok',period,account_period_id:3,closed_state:{period,closed:true,label:'已月结',note:'真实关闭'},
    period_close:{period,status:'ok'},curr_vat:100,target_income_tax:20,depreciation_count:3,
    income_tax_unconfirmed:false,income_tax_note:'',...overrides}
}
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
    financeApi.monthClose.mockResolvedValue(receipt())
    const result = await runMonthClose('2026-06')

    expect(result).toEqual(receipt())
    expect(financeApi.monthClose).toHaveBeenCalledTimes(1)
    expect(financeApi.monthClose).toHaveBeenCalledWith('2026-06')
    expect(ElMessageBox.confirm).not.toHaveBeenCalled()
  })

  it('409 时展示金额与利润影响，针对该项确认后才重发 false', async () => {
    financeApi.monthClose
      .mockRejectedValueOnce(confirmRequired())
      .mockResolvedValueOnce(receipt())
    ElMessageBox.confirm.mockResolvedValue('confirm')

    const result = await runMonthClose('2026-06')

    expect(result).toEqual(receipt())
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
    financeApi.monthClose.mockRejectedValueOnce(confirmRequired()).mockResolvedValueOnce(receipt())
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
      .mockResolvedValueOnce(receipt())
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
      closed_state: { period:'2026-06',closed: true, label: '已月结' },
    })

    expect(notice.type).toBe('success')
    expect(notice.text).toContain('2026-06 月结完成')
    expect(notice.text).toContain('已月结')
  })

  it('执行成功但期间未关闭时不得提示完成', () => {
    const notice = monthCloseResultMessage('2026-06', {
      status: 'ok',
      closed_state: { period:'2026-06',closed: false, label: '未月结' },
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


describe('正确属期、原券身份与实际回执才允许后续确认',()=>{
  beforeEach(()=>vi.resetAllMocks())
  it.each(['wrong-period','wrong-action','wrong-status','missing-projects'])('%s 的确认响应不得触发第二次POST',async kind=>{
    const rejected=confirmRequired()
    if(kind==='wrong-period')rejected.response.data.error.data.period='2026-05'
    if(kind==='wrong-action')rejected.response.data.error.action='none'
    if(kind==='wrong-status')rejected.response.status=422
    if(kind==='missing-projects')delete rejected.response.data.error.data.unclosed_projects
    financeApi.monthClose.mockRejectedValueOnce(rejected).mockResolvedValueOnce(receipt())
    ElMessageBox.confirm.mockResolvedValue('confirm')
    await expect(runMonthClose('2026-06')).rejects.toBe(rejected)
    expect(financeApi.monthClose).toHaveBeenCalledTimes(1)
    expect(ElMessageBox.confirm).not.toHaveBeenCalled()
  })
  it.each(['wrong-period','wrong-closed-period','wrong-phase-period','missing-amount','wrong-amount-type','wrong-status','wrong-force-period-id'])(
    '%s 的200回执不是本次成功，不自动重做',async kind=>{
      const result=receipt()
      if(kind==='wrong-period')result.period='2026-05'
      if(kind==='wrong-closed-period')result.closed_state.period='2026-05'
      if(kind==='wrong-phase-period')result.period_close.period='2026-05'
      if(kind==='missing-amount')delete result.curr_vat
      if(kind==='wrong-amount-type')result.target_income_tax='20'
      if(kind==='wrong-status')result.status='failed'
      if(kind==='wrong-force-period-id')result.account_period_id=4
      financeApi.monthClose.mockResolvedValueOnce(result)
      const options=kind==='wrong-force-period-id'?{force:true,reason:'实际重结依据',expectedPeriodId:3,
        expectedCloseMoveIds:[10,12],scope:{_boundLedgerUid:'a'.repeat(32)},isCurrent:()=>true}:null
      await expect(runMonthClose('2026-06',options)).rejects.toMatchObject({name:'DecodeError'})
      expect(financeApi.monthClose).toHaveBeenCalledTimes(1)
      expect(ElMessageBox.confirm).not.toHaveBeenCalled()
    })
  it('旧关期状态即使closed=true也不是当前选中期的完成证据',()=>{
    expect(monthCloseResultMessage('2026-06',{closed_state:{period:'2026-05',closed:true,label:'已月结'}}).type).toBe('warning')
  })
  it('合法原期的幂等回执允许真实空金额，不冒称0',async()=>{
    const replay=receipt('2026-06',{idempotent_replay:true,curr_vat:null,target_income_tax:null,
      income_tax_unconfirmed:null,income_tax_note:null,period_close:{period:'2026-06',status:'skipped'}})
    financeApi.monthClose.mockResolvedValueOnce(replay)
    expect(await runMonthClose('2026-06')).toEqual(replay)
    expect(financeApi.monthClose).toHaveBeenCalledTimes(1)
  })
})
