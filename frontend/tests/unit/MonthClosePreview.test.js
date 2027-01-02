import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import {setActivePinia,createPinia} from 'pinia'
import {fixtureLedger} from './ledgerScopeFixture'

// 状态词走 /api/enums（唯一真相源），测试注入同一份值集与标签
const BANK_STATE_LABELS = {
  no_accounts: '无适用银行账户',
  not_started: '未对账',
  unconfirmed: '有调节表未确认',
  confirmed: '已对账',
  unavailable: '读取失败',
}
const enumsState = {
  enums: {
    values: { bank_reconciliation_state: Object.keys(BANK_STATE_LABELS) },
    labels: { bank_reconciliation_state: BANK_STATE_LABELS },
  },
  status: 'success',
  error: null,
  loadedAccountId: '1',
}

// 月结预检面板：状态词与金额口径必须直说，不能被合并成"已完成"
const routerPush = vi.fn()
vi.mock('vue-router', () => ({ useRouter: () => ({ push: routerPush }) }))

vi.mock('../../src/api/finance', () => ({
  default: { monthClosePreview: vi.fn() },
}))

import financeApi from '../../src/api/finance'
import MonthClosePreview from '../../src/components/MonthClosePreview.vue'
import { useEnumsStore } from '../../src/stores/enums'

function basePreview(overrides = {}) {
  const period=overrides.period??'2026-06'
  return {
    period,
    account_id: 11,
    readonly: true,
    can_close: true,
    blockers: [],
    closed_state: { period, closed: false, label: '未月结', note: '本属期尚未月结', source: 'x' },
    force_review:{period,can_force:false,account_period_id:null,original_move_ids:[],original_moves:[],reason:'未月结'},
    reconciliation:{period,read_only:true,scope:'合成已有核对范围',checks:[]},
    qualification: { status: 'confirmed', note: '资格已确认，delta 可在月结执行时过账' },
    projected_income_tax: { profit: 0, target: 0, posted: 0, delta: 0, postable: true, note: '' },
    projected_pnl_carry: { items: [], total_revenue: 0, total_expense: 0, net_profit: 0, year_end: false, year_end_transfer: null, already_closed: false },
    unclosed_projects: null,
    bank_reconciliation: {
      state: 'not_started', all_confirmed: false, blocking: false,
      unconfirmed_count: 0, started_count: 0, account_count: 1,
      items: [{ bank_account_id: 1, bank_name: '农业银行', account_number: '6222001', status: null, confirmed: false, state: 'not_started' }],
      note: '1 个银行账户本属期未建立调节表：银行对账未开始',
    },
    pending_items: {
      items: [], total: 0, by_source: {}, amount_known_total: null,
      amount_unknown_count: 0, coverage_gaps: ['无票费用与暂估日期目前只记在备注里'],
      note: '清单只含已结构化、可回查的待核项；未列出的资料不等于已核清。',
    },
    sources: [],
    ...overrides,
  }
}

let pinia

function render() {
  return mount(MonthClosePreview, {
    props: { period: '2026-06' },
    global: {
      plugins: [pinia],
      stubs: {
        'el-button': { template: '<button><slot /></button>' },
        'el-alert': { template: '<div class="alert"><slot name="title" /><slot /></div>' },
        'el-collapse': { template: '<div><slot /></div>' },
        'el-collapse-item': { template: '<div><slot /></div>' },
      },
    },
  })
}

beforeEach(() => {
  pinia = createPinia()
  localStorage.clear();fixtureLedger(pinia)
  useEnumsStore().$patch(enumsState)
  routerPush.mockReset()
  financeApi.monthClosePreview.mockReset()
})

describe('月结预检面板', () => {
  it('没有调节表时显示"未对账"，不出现"已对账"或"全部已确认"', async () => {
    financeApi.monthClosePreview.mockResolvedValue(basePreview())
    const wrapper = render()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('未对账')
    expect(text).not.toContain('已对账')
    expect(text).not.toContain('全部已确认')
    // 展示状态与执行权限分开：未对账但可执行，两句话同时出现
    expect(text).toContain('可执行')
    wrapper.unmount()
  })

  it('调节表已确认时显示"已对账"', async () => {
    financeApi.monthClosePreview.mockResolvedValue(basePreview({
      bank_reconciliation: {
        state: 'confirmed', all_confirmed: true, blocking: false,
        unconfirmed_count: 0, started_count: 1, account_count: 1,
        items: [{ bank_account_id: 1, bank_name: '农业银行', account_number: '6222001', status: 'confirmed', confirmed: true, state: 'confirmed' }],
        note: '1 个银行账户的调节表均已确认',
      },
    }))
    const wrapper = render()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('已对账')
    expect(text).not.toContain('未对账')
    wrapper.unmount()
  })

  it('金额未知的待核项显示"金额未知"，不显示 ¥0', async () => {
    financeApi.monthClosePreview.mockResolvedValue(basePreview({
      pending_items: {
        items: [
          { source_type: 'invoice_intake', subject: '资料 #1 · 水电费.jpg', period: null, amount: null,
            impact: '原件待处理：尚未入账、未关联发票；不影响任何已入账凭证金额', route: '/intake', detail: {} },
          { source_type: 'personal_advance_repayment', subject: '待分配偿还 #2', period: null, amount: 10000,
            impact: '已入账的偿还款尚未指定冲哪张垫付单：垫付台账未还合计不变，不得再次付款', route: '/personal-advances', detail: {} },
        ],
        total: 2, by_source: { invoice_intake: 1, personal_advance_repayment: 1 },
        amount_known_total: 10000, amount_unknown_count: 1,
        coverage_gaps: [], note: '未列出的资料不等于已核清。',
      },
    }))
    const wrapper = render()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('金额未知')
    expect(text).not.toContain('¥0.00')
    expect(text).toContain('¥10000.00')
    expect(text).toContain('其中 1 项金额未知，未按 0 计。')
    wrapper.unmount()
  })

  it('旧请求晚到不会覆盖新期间的读数（防串期）', async () => {
    let resolveOld
    const oldPromise = new Promise((resolve) => { resolveOld = resolve })
    financeApi.monthClosePreview
      .mockImplementationOnce(() => oldPromise)
      .mockResolvedValueOnce(basePreview({
        period: '2026-07',
        closed_state: { period: '2026-07', closed: true, label: '已月结', note: '已月结', source: 'x' },
      }))

    const wrapper = render()
    await flushPromises()

    // 切换期间触发第二次请求，并让它先返回
    await wrapper.setProps({ period: '2026-07' })
    await flushPromises()
    expect(wrapper.text()).toContain('已月结')

    // 旧请求（2026-06）现在才返回，必须被丢弃
    resolveOld(basePreview({ period: '2026-06' }))
    await flushPromises()
    expect(wrapper.text()).toContain('已月结')
    expect(wrapper.text()).not.toContain('未月结')
    wrapper.unmount()
  })

  it('预检内嵌的核对结果按四态分项展示，与报表页同一份', async () => {
    financeApi.monthClosePreview.mockResolvedValue(basePreview({
      reconciliation: {
        check: 'reconciliation_summary',
        check_label: '核对结果',
        read_only: true,
        period:'2026-06',
        scope: '核对结果只用于说明、定位和阻断，不改报表原值；报表页、月结预览和助手读同一份。',
        checks: [
          {
            key: 'balance_sheet_equation', label: '资产负债表等式', state: 'balanced', state_label: '平衡',
            valid: true, identity: 'self_evident', independent: false,
            boundary: '资产负债表等式成立只证明同一总账的两种算法复算一致，标 self_evident，不计入独立验证，不代表账务无误；能否继续以业务核对、银行对账和月结结论为准。',
            route: '/financial-reports?tab=balance-sheet', route_label: '查看对应科目明细',
          },
          {
            key: 'business_reconciliation', label: '业务核对', state: 'differences_found', state_label: '有差异',
            states: ['differences_found', 'needs_review'], state_labels: ['有差异', '待核'],
            has_differences: true, has_pending: true, run: true,
            coverage: {
              sections: ['销售、采购、退货', '期初与报表'],
              skipped: [{ section: 'inventory_cost', object: '库存明细剩余价值', reason: '未提供库存缓存快照（按截止日期核对时跳过当前缓存）' }],
              note: '',
            },
            verification: { note: '同源复算（self_evident）只证明复算一致，不计入独立验证。' },
            items: [], note: '有差异 1 项、待核 1 项；两类同时存在，均须逐项处理。',
          },
          {
            key: 'bank_reconciliation', label: '银行对账', state: 'not_started', state_label: '未对账',
            all_confirmed: false, blocking: false, note: '未对账：银行对账未开始',
            route: '/bank-reconcile', route_label: '查看对应银行账户的调节表',
          },
          {
            key: 'month_end', label: '月结', state: 'blocked', state_label: '暂不能结账',
            period: '2026-06', can_close: false, blockers: [], note: '存在未结转项目成本',
            route: '/period-end-tax?tab=close', route_label: '查看差异，按原单处理后重新核对',
          },
        ],
      },
    }))
    const wrapper = render()
    await flushPromises()

    const panel = wrapper.find('[data-testid="reconciliation-checks"]')
    expect(panel.exists()).toBe(true)
    expect(panel.text()).toContain('有差异、待核')
    expect(panel.text()).toContain('覆盖范围：销售、采购、退货、期初与报表')
    expect(panel.text()).toContain('未提供库存缓存快照')
    expect(panel.text()).toContain('不计入独立验证')
    expect(panel.text()).toContain('暂不能结账')
    expect(panel.text()).not.toContain('可以继续')
    wrapper.unmount()
  })

  it('预检读取失败时明确报错，不显示成"没有问题"', async () => {
    financeApi.monthClosePreview.mockRejectedValue(new Error('网络不可用'))
    const wrapper = render()
    await flushPromises()

    expect(wrapper.text()).toContain('网络不可用')
    expect(wrapper.text()).toContain('不能当作')
    expect(wrapper.text()).not.toContain('可执行')
    wrapper.unmount()
  })
})


describe('月结预检的确切账期及完整状态证据',()=>{
  it.each(['missing-blockers','missing-pending','wrong-can-close-type','wrong-closed-period','wrong-force-period','wrong-reconciliation-period','wrong-account'])(
    '%s 不能当作当前可执行预检',async kind=>{
      const response=basePreview()
      if(kind==='missing-blockers')delete response.blockers
      if(kind==='missing-pending')delete response.pending_items
      if(kind==='wrong-can-close-type')response.can_close='false'
      if(kind==='wrong-closed-period')response.closed_state.period='2026-05'
      if(kind==='wrong-force-period')response.force_review.period='2026-05'
      if(kind==='wrong-reconciliation-period')response.reconciliation.period='2026-05'
      if(kind==='wrong-account')response.account_id=22
      financeApi.monthClosePreview.mockResolvedValueOnce(response).mockResolvedValueOnce(basePreview())
      const wrapper=render()
      try{
        await flushPromises()
        expect(wrapper.find('.alert').exists()).toBe(true)
        expect(wrapper.text()).toContain('不能当作')
        expect(wrapper.text()).not.toContain('当前没有可识别的待核事项')
        expect(wrapper.emitted('loaded').at(-1)).toEqual([null])
        const actual=await wrapper.vm.refresh()
        expect(actual.period).toBe('2026-06')
        expect(actual.account_id).toBe(11)
        expect(wrapper.find('.alert').exists()).toBe(false)
        expect(wrapper.text()).toContain('可执行')
        expect(wrapper.emitted('loaded').at(-1)[0].can_close).toBe(true)
      }finally{wrapper.unmount()}
    })
  it('正式异常账态的closed及待核计数null不能伪造为空清单',async()=>{
    const response=basePreview({can_close:false,
      blockers:[{code:'VALIDATION_ERROR',message:'合成异常账态',source:'database'}],
      closed_state:{period:'2026-06',closed:null,label:'月结状态不可读',note:'合成读取异常'},
      pending_items:{items:[],total:null,amount_unknown_count:null,coverage_gaps:[],note:'合成待核'},
    })
    financeApi.monthClosePreview.mockResolvedValue(response)
    const wrapper=render()
    try{
      await flushPromises()
      expect(wrapper.text()).toContain('月结状态不可读')
      expect(wrapper.text()).toContain('待核事项清单不可读')
      expect(wrapper.text()).not.toContain('当前没有可识别的待核事项')
      expect(wrapper.emitted('loaded').at(-1)[0].can_close).toBe(false)
      expect(wrapper.emitted('loaded').at(-1)[0].pending_items.total).toBeNull()
    }finally{wrapper.unmount()}
  })
})
