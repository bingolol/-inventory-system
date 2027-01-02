import { createLedgerPinia } from '../support/ledger-pinia'
/**
 * 银行流水页「账内计算余额」列的界面消费判据。
 *
 * 分开钉：①列名明示是账内计算余额，不冒充银行原文逐笔余额；
 * ②后端给 null（未核实）时界面显示「未核实」，不被金额格式化折成 0.00；
 * ③有依据时展示银行原文观察点（对账单号/边界/金额/录入方式），与账内计算值分开；
 * ④读取失败显式报错并给重新读取入口，不留旧数字冒充当前结果。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'

vi.mock('../../src/api/bankAccounts', () => ({
  default: { getBankAccounts: vi.fn(), createBankAccount: vi.fn(), updateBankAccount: vi.fn(), deleteBankAccount: vi.fn() }
}))
vi.mock('../../src/api/bankTransactions', () => ({
  default: { getBankTransactions: vi.fn(), reverseBankTransaction: vi.fn(), recognizeBankTransaction: vi.fn(async () => ({})) }
}))
vi.mock('../../src/api/personalAdvances', () => ({
  default: {
    getPersonalAdvances: vi.fn(async () => ({ items: [] })),
    getPersonalAdvanceTotals: vi.fn(async () => ({
      total_amount: 0, paid_amount: 0, remaining_amount: 0,
      pending_repayment_amount: 0, remaining_after_pending: 0,
    })),
    getUnallocatedRepayments: vi.fn(async () => []),
    createUnallocatedRepayment: vi.fn(async () => ({})),
    reverseUnallocatedRepayment: vi.fn(async () => ({})),
    createPersonalAdvance: vi.fn(),
    repayPersonalAdvance: vi.fn(),
    listPersonalAdvanceRepayments: vi.fn(),
    reversePersonalAdvance: vi.fn(),
    reversePersonalAdvanceRepayment: vi.fn(),
  }
}))
vi.mock('../../src/api/common', () => ({
  default: {
    getEnums: vi.fn(async () => ({
      values: { bank_balance_status: ['computed', 'no_basis', 'basis_inconsistent', 'basis_conflict'] },
      labels: {
        bank_balance_status: {
          computed: '账内计算余额',
          no_basis: '未核实（无余额依据）',
          basis_inconsistent: '未核实（余额依据自身不平）',
          basis_conflict: '待核对（多个依据算出不同余额）',
        },
      },
    })),
  }
}))

import bankAccountsApi from '../../src/api/bankAccounts'
import bankTxApi from '../../src/api/bankTransactions'
import BankAccounts from '../../src/views/BankAccounts.vue'

const stubs = {
  PageHeader: { template: '<div><slot name="actions" /></div>' },
  FilterBar: { template: '<div><slot /></div>' },
  FormField: { template: '<div><slot /></div>' },
  FormGroup: { template: '<div><slot /></div>' },
  ActionColumn: { template: '<div class="action-spy" />' },
  StatCards: { template: '<div class="stat-cards-spy" />' },
  'el-card': { template: '<div><slot /><slot name="footer" /></div>' },
  'el-dialog': { template: '<div class="dialog-spy"><slot /><slot name="footer" /></div>' },
  'el-drawer': { template: '<div><slot /></div>' },
  'el-form': { template: '<form><slot /></form>', methods: { validate: () => Promise.resolve(true) } },
  'el-select': { template: '<select><slot /></select>' },
  'el-option': true,
  'el-input': { props: ['modelValue'], template: '<input :value="modelValue" />' },
  'el-input-number': true,
  'el-radio-group': { template: '<div><slot /></div>' },
  'el-radio': { template: '<label><slot /></label>' },
  'el-button': { template: '<button><slot /></button>' },
  'el-table': { template: '<div><slot /></div>', props: ['data'] },
  'el-table-column': { template: '<div />', props: ['prop', 'label'] },
  'el-empty': true,
  'el-tag': { template: '<span><slot /></span>' },
  'el-icon': { template: '<span><slot /></span>' },
  'el-date-picker': true,
  'el-switch': true,
  Plus: true,
}

function mountWith(component) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:c(.*)*', component }] })
  return mount(component, {
    global: { plugins: [createLedgerPinia(), router], stubs, directives: { loading: {} } }
  })
}

const ORDER_NOTE = '按交易时间排序；同一时点按录入时间先后，再按账内编号。这是账内计算顺序，不是银行原文的交易序号。'
const BASIS = {
  statement_id: 12, kind: 'closing', boundary_date: '2025-12-18', amount: '2000.00',
  source_type: 'screenshot', source_label: '网页截图',
  source_detail: '银行明细_20251218两笔收款.jpg sha256=5f8590d8',
}

function row(id, balance, status, basis) {
  return {
    id, transaction_type: 'inflow', amount: '0.01', reference_no: '', description: '利息',
    transaction_date: '2025-12-21T00:00:00', related_entity_type: null, related_entity_id: null,
    is_reversed: false, balance_after: balance, balance_status: status,
    balance_basis: basis, balance_order_basis: ORDER_NOTE,
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  bankAccountsApi.getBankAccounts.mockResolvedValue({
    items: [{ id: 1, bank_name: '虚构农行', account_number: '22478401040025143', balance: 27419.38 }]
  })
})

describe('银行流水页：账内计算余额列', () => {
  it('真实银行分页的items、ID和资料才能选择与编辑；错信封不读流水、不写银行',async()=>{
    const bank={id:17,bank_name:'合成银行甲',account_number:'SYN-A-0001',balance:'0.00',description:'合成独立备注'}
    bankAccountsApi.getBankAccounts.mockResolvedValueOnce({invalid_accounts_envelope:{items:[bank],total:1}})
    bankTxApi.getBankTransactions.mockResolvedValue({items:[],total:0,summary:{inflow_total:'0.00',outflow_total:'0.00'}})
    const wrapper=mountWith(BankAccounts)
    try{
      await flushPromises()
      expect(wrapper.find('[data-testid="bank-tx-load-error"]').exists()).toBe(true)
      expect(wrapper.text()).not.toContain('暂无流水记录')
      expect(bankTxApi.getBankTransactions).not.toHaveBeenCalled()
      bankAccountsApi.getBankAccounts.mockResolvedValue({total:1,items:[bank]})
      await wrapper.find('[data-testid="bank-tx-load-error"] button').trigger('click')
      await flushPromises()
      expect(wrapper.find('[data-testid="bank-tx-load-error"]').exists()).toBe(false)
      expect(bankTxApi.getBankTransactions).toHaveBeenCalledWith(bank.id,{page_size:100})
      const state=wrapper.vm.$.setupState
      expect(state.currentAccount).toMatchObject(bank)
      expect(state.statItems[0].label).toBe(bank.bank_name)
      expect(state.statItems[0].value).toBe('0.00')
      state.editAccount(state.currentAccount)
      expect(state.accountForm).toMatchObject({bank_name:bank.bank_name,account_number:bank.account_number,
        balance:bank.balance,description:bank.description})
      expect(bankAccountsApi.createBankAccount).not.toHaveBeenCalled()
      expect(bankAccountsApi.updateBankAccount).not.toHaveBeenCalled()
    }finally{wrapper.unmount()}
  })

  it('列名是「账内计算余额」，不再叫「余额」', async () => {
    bankTxApi.getBankTransactions.mockResolvedValue({
      total: 1, items: [row(10, '2000.01', 'computed', BASIS)],
      summary: { inflow_total: '0.01', outflow_total: '0.00' },
    })
    const wrapper = mountWith(BankAccounts)
    await flushPromises()
    const headers = wrapper.find('table.tbl').findAll('th').map(th => th.text())
    expect(headers).toContain('账内计算余额')
    expect(headers).not.toContain('余额')
  })

  it('算得出时显示金额，并单独展示银行原文依据（对账单号/边界/金额/录入方式）', async () => {
    bankTxApi.getBankTransactions.mockResolvedValue({
      total: 1, items: [row(10, '2000.01', 'computed', BASIS)],
      summary: { inflow_total: '0.01', outflow_total: '0.00' },
    })
    const wrapper = mountWith(BankAccounts)
    await flushPromises()
    expect(wrapper.find('[data-testid="bank-balance-computed"]').text()).toBe('2,000.01')
    expect(wrapper.find('[data-testid="bank-balance-unverified"]').exists()).toBe(false)
    const basisBar = wrapper.find('[data-testid="bank-balance-basis"]')
    expect(basisBar.exists()).toBe(true)
    expect(basisBar.text()).toContain('对账单 #12')
    expect(basisBar.text()).toContain('2025-12-18')
    expect(basisBar.text()).toContain('日终')
    expect(basisBar.text()).toContain('2,000.00')
    expect(basisBar.text()).toContain('网页截图')
    expect(wrapper.text()).toContain('不是银行原文的交易序号')
  })

  it('后端给 null 时显示「未核实」，绝不显示 0.00', async () => {
    bankTxApi.getBankTransactions.mockResolvedValue({
      total: 2,
      items: [row(10, null, 'no_basis', null), row(11, null, 'basis_conflict', null)],
      summary: { inflow_total: '0.02', outflow_total: '0.00' },
    })
    const wrapper = mountWith(BankAccounts)
    await flushPromises()
    const cells = wrapper.findAll('[data-testid="bank-balance-unverified"]')
    expect(cells.length).toBe(2)
    expect(cells[0].text()).toBe('未核实')
    expect(cells[0].attributes('title')).toBe('未核实（无余额依据）')
    expect(cells[1].attributes('title')).toBe('待核对（多个依据算出不同余额）')
    expect(wrapper.findAll('[data-testid="bank-balance-computed"]').length).toBe(0)
    // 关键反证：金额格式化会把 null 折成 0.00，余额列不许出现它
    const balanceCells = wrapper.find('table.tbl').findAll('tr').slice(1).map(tr => tr.findAll('td')[4].text())
    expect(balanceCells).toEqual(['未核实', '未核实'])
    expect(balanceCells.join()).not.toContain('0.00')
    expect(wrapper.find('[data-testid="bank-balance-no-basis"]').exists()).toBe(true)
  })

  it('读取失败显式报错并给重新读取入口，不留旧数字；重读成功后错误条消失', async () => {
    bankTxApi.getBankTransactions.mockRejectedValueOnce(
      Object.assign(new Error('boom'), { response: { data: { error: { message: '银行流水数据格式异常' } } } })
    )
    const wrapper = mountWith(BankAccounts)
    await flushPromises()
    const errBar = wrapper.find('[data-testid="bank-tx-load-error"]')
    expect(errBar.exists()).toBe(true)
    expect(errBar.text()).toContain('银行流水数据格式异常')
    expect(errBar.text()).toContain('重新读取')
    expect(wrapper.find('table.tbl').exists()).toBe(false)
    // #367：读取失败不得同时宣称「暂无流水记录」——那是另一件事
    expect(wrapper.text()).not.toContain('暂无流水记录')
    expect(wrapper.find('[data-testid="bank-tx-empty"]').exists()).toBe(false)

    bankTxApi.getBankTransactions.mockResolvedValue({
      total: 1, items: [row(10, '2000.01', 'computed', BASIS)],
      summary: { inflow_total: '0.01', outflow_total: '0.00' },
    })
    await errBar.find('button').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="bank-tx-load-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="bank-balance-computed"]').text()).toBe('2,000.01')
  })

  it('响应缺 total 时显示读取失败，不冒充成功空流水', async () => {
    bankTxApi.getBankTransactions.mockResolvedValue({
      items: [], summary: { inflow_total: '0.00', outflow_total: '0.00' },
    })
    const wrapper = mountWith(BankAccounts)
    await flushPromises()

    expect(wrapper.find('[data-testid="bank-tx-load-error"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="bank-tx-empty"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('暂无流水记录')
  })

  it('请求成功且确实没有流水时才显示「暂无流水记录」', async () => {
    bankTxApi.getBankTransactions.mockResolvedValue({
      total: 0, items: [], summary: { inflow_total: '0.00', outflow_total: '0.00' },
    })
    const wrapper = mountWith(BankAccounts)
    await flushPromises()
    expect(wrapper.find('[data-testid="bank-tx-empty"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('暂无流水记录')
    expect(wrapper.find('[data-testid="bank-tx-load-error"]').exists()).toBe(false)
  })

  it('失败后重试成功：错误条消失、空态出现（列表与合计按新响应恢复）', async () => {
    bankTxApi.getBankTransactions
      .mockRejectedValueOnce(Object.assign(new Error('boom'), {
        response: { data: { error: { message: '银行流水数据格式异常' } } },
      }))
      .mockResolvedValueOnce({ total: 0, items: [], summary: { inflow_total: '0.00', outflow_total: '0.00' } })
    const wrapper = mountWith(BankAccounts)
    await flushPromises()
    expect(wrapper.find('[data-testid="bank-tx-load-error"]').exists()).toBe(true)

    await wrapper.find('[data-testid="bank-tx-load-error"] button').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="bank-tx-load-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="bank-tx-empty"]').exists()).toBe(true)
  })
})
