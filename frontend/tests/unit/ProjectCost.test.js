import { createLedgerPinia, testBinding } from '../support/ledger-pinia'
import { useAccountStore } from '../../src/stores/account'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { nextTick } from 'vue'

vi.mock('../../src/api/projects', () => ({
  default: {
    getProjects: vi.fn(),
    getCollectableAdvances: vi.fn(),
    getProjectCostEntries: vi.fn(),
    getProjectTransfers: vi.fn(),
    createProject: vi.fn(),
    createProjectIssue: vi.fn(),
    createProjectCostEntry: vi.fn(),
    transferProjectCost: vi.fn(),
    reverseProjectCostTransfer: vi.fn(),
  },
}))
vi.mock('../../src/api/common', () => ({ default: { getEnums: vi.fn() } }))

import ProjectCost from '../../src/views/ProjectCost.vue'
import projectsApi from '../../src/api/projects'
import commonApi from '../../src/api/common'
import { today } from '../../src/utils/date'

// /api/enums 的真实形状（值与标签都由 backend/enums.py 派生）
const ENUMS = {
  values: {
    project_status: ['active', 'closed'],
    project_cost_entry_type: ['issue_materials', 'outsource_services', 'labor', 'hardware_no_invoice'],
    project_cost_transfer_status: ['posted', 'reversed'],
  },
  labels: {
    project_status: { active: '进行中', closed: '已关闭' },
    project_cost_entry_type: {
      issue_materials: '领用材料', outsource_services: '外包服务', labor: '人工',
      hardware_no_invoice: '无票硬件（明细待核）',
    },
    project_cost_transfer_status: { posted: '已结转', reversed: '已红冲' },
  },
}

// 表格桩：真正把每行的默认插槽渲染出来，才能断言单元格显示的是中文标签
const ElTableStub = {
  name: 'ElTableStub',
  props: { data: { type: Array, default: () => [] } },
  provide() {
    return { tableData: () => this.data }
  },
  template: '<div class="el-table-stub"><slot /><slot name="empty" v-if="!data.length" /></div>'
}
const ElTableColumnStub = {
  name: 'ElTableColumnStub',
  inject: { tableData: { from: 'tableData', default: () => () => [] } },
  props: ['label', 'prop', 'type'],
  template: '<div class="el-table-column-stub" :data-label="label"><span v-for="row in tableData()" :key="row.id" class="cell"><slot :row="row">{{ row[prop] }}</slot></span></div>'
}

const stubs = {
  StatCards: {
    props: ['items'],
    template: '<div class="stats"><span v-for="s in items" :key="s.label" class="stat">{{ s.label }} {{ s.value }}</span></div>'
  },
  PageHeader: { template: '<div><slot /><slot name="actions" /></div>' },
  FilterBar: { template: '<div><slot /></div>' },
  FormGroup: { template: '<div><slot /></div>' },
  FormField: { props: ['label'], template: '<div class="ff"><span class="ff-label">{{ label }}</span><slot /></div>' },
  ActionColumn: {
    props: ['actions'],
    emits: ['click'],
    template: '<div class="actions"><button v-for="a in actions" :key="a.key" class="act" :disabled="a.disabled" @click="$emit(\'click\', a.key)">{{ a.label }}</button></div>'
  },
  'el-card': { template: '<div><slot /><slot name="header" /></div>' },
  'el-dialog': { template: '<div class="dlg"><slot /><slot name="footer" /></div>' },
  'el-drawer': { template: '<div class="drawer"><slot /></div>' },
  'el-form': { template: '<form><slot /></form>', methods: { validate: () => Promise.resolve(true), clearValidate: () => {} } },
  'el-select': { props: ['modelValue'], emits: ['update:modelValue'], template: '<select :value="modelValue" @change="$emit(\'update:modelValue\', $event.target._value ?? $event.target.value)"><slot /></select>' },
  'el-option': { props: ['label', 'value', 'disabled'], template: '<option :value="value" :disabled="disabled">{{ label }}</option>' },
  'el-input': {
    props: ['modelValue', 'type'],
    emits: ['update:modelValue'],
    template: '<textarea v-if="type === \'textarea\'" :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" /><input v-else :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" />',
  },
  'el-alert': { props:['title'],template:'<div>{{title}}</div>' },
  'el-button': { props: ['loading','disabled'], emits: ['click'], template: '<button :disabled="loading||disabled" @click="$emit(\'click\')"><slot /></button>' },
  'el-table': ElTableStub,
  'el-table-column': ElTableColumnStub,
  'el-empty': true,
  'el-tag': { template: '<span class="tag"><slot /></span>' },
  'el-icon': { template: '<span><slot /></span>' },
  'el-date-picker': { props: ['modelValue'], template: '<input class="date" :value="modelValue" />' },
}

const LIST_BODY = {
  total: 2,
  items: [
    { id: 1, name: '联通硬件项目', status: 'active', collected_total: 5387, transferred_amount: 0, unclosed_amount: 5387, created_at: '2026-06-01T09:00:00' },
    { id: 2, name: '外包安装项目', status: 'closed', collected_total: 1500, transferred_amount: 1500, unclosed_amount: 0, created_at: '2026-06-02T09:00:00' },
  ],
  // 后端合计：与逐行相加故意不同，用来证明页面读的是后端字段而不是自己加总
  totals: { collected_total: 9000, transferred_total: 1500, unclosed_total: 7500 },
}

const ENTRIES_BODY = {
  total: 2,
  project_id: 1, project_name: '联通硬件项目', status: 'active',
  items: [{
    id: 11, entry_type: 'hardware_no_invoice', amount: 5387, transferred: false,
    transfer_id: null, source: { source_type: 'personal_advance', source_id: '4' },
    source_label: '个人垫付单 PA-2026-0025', advance_no: 'PA-2026-0025',
    voucher_ref: 9, voucher_date: '2026-06-30',
    voucher_label: '沿用个人垫付单凭证 #9',
    notes: '联通项目硬件，暂称「交换机一批」；日期暂估；明细及票据待核',
    pending_details: true, pending_details_label: '明细及票据待核',
  }, {
    id: 12, entry_type: 'labor', amount: 200, transferred: false,
    transfer_id: null, source: null, source_label: null, advance_no: null,
    voucher_ref: 10, voucher_date: '2026-06-06',
    voucher_label: '本行新建凭证 #10', notes: '临时工搬运',
    pending_details: false, pending_details_label: null,
  }],
  totals: { collected_total: 5587, transferred_total: 0, unclosed_amount: 5587 },
}

// 可关联的垫付单候选（#290）：一张可关联、一张已被归集
const COLLECTABLE_BODY = {
  ledger_state:'ready',
  total: 2,
  note: '只列借方为 4001 生产成本、未冲红、有已过账凭证的垫付单；已关联过的不再可选',
  items: [{
    id: 25, advance_no: 'PA-2026-0025', advancer_name: '陈洪亮', amount: 5387,
    advance_date: '2026-06-30T00:00:00', description: '联通项目硬件，暂称交换机一批',
    voucher_ref: 77, collected_entry_id: null, collectable: true,
  }, {
    id: 24, advance_no: 'PA-2026-0024', advancer_name: '陈洪亮', amount: 200,
    advance_date: '2026-03-31T00:00:00', description: '一季度临时工',
    voucher_ref: 74, collected_entry_id: 3, collectable: false,
  }],
}

const TRANSFERS_BODY = {
  total: 1,
  project_id: 1, project_name: '联通硬件项目', status: 'active',
  items: [{
    id: 3, transfer_date: '2026-06-30', amount: 5387, entry_count: 1, status: 'posted',
    voucher_ref: 10, notes: '',
    entries: [{ entry_id: 11, entry_type: 'outsource_services', amount: 5387 }],
  }],
  balance: {
    collected_total: 5387, transferred_total: 5387, unclosed_amount: 0,
    production_cost: {
      account_code: '4001', closing_debit_balance: 5387,
      by_project: [{ project_id: 1, project_name: '联通硬件项目', collected_total: 5387, transferred_total: 0, unclosed_amount: 5387 }],
    },
  },
}

async function mountView(pinia = createLedgerPinia()) {
  const wrapper = mount(ProjectCost, {
    global: { plugins: [pinia], stubs, directives: { loading: {} } },
  })
  await flushPromises()
  await nextTick()
  return wrapper
}

const transferResult = (projectId, id, status) => ({
  success: true, entity_type: 'project_transfer', entity_id: id,
  data: { project_id: projectId, transfer_id: id, status },
})

const buttonByText = (wrapper, text) =>
  wrapper.findAll('button').find(b => b.text().includes(text))

const actionButton = (wrapper, text, index = 0) => {
  const matches = wrapper.findAll('.actions .act').filter(b => b.text() === text)
  return matches[index]
}

beforeEach(() => {
  vi.clearAllMocks()
  commonApi.getEnums.mockResolvedValue(ENUMS)
  projectsApi.getProjects.mockResolvedValue(LIST_BODY)
  projectsApi.getCollectableAdvances.mockResolvedValue(COLLECTABLE_BODY)
  projectsApi.getProjectCostEntries.mockResolvedValue(ENTRIES_BODY)
  projectsApi.getProjectTransfers.mockResolvedValue(TRANSFERS_BODY)
  projectsApi.createProject.mockResolvedValue({ entity_id: 9, data: { id: 9 } })
  projectsApi.transferProjectCost.mockResolvedValue(transferResult(1, 3, 'posted'))
  projectsApi.reverseProjectCostTransfer.mockResolvedValue(transferResult(1, 3, 'reversed'))
})

describe('ProjectCost 项目成本页', () => {
  it('列表渲染项目与状态中文标签，合计读后端字段不做前端加总', async () => {
    const wrapper = await mountView()
    const text = wrapper.text()
    expect(text).toContain('联通硬件项目')
    expect(text).toContain('外包安装项目')
    expect(text).toContain('进行中')
    expect(text).toContain('已关闭')

    // 逐行相加是 6887.00，后端合计给的是 9000.00：页面必须显示后端字段
    const stats = wrapper.findAll('.stat').map(s => s.text())
    expect(stats).toContain('归集合计 9,000.00')
    expect(stats).toContain('未结转（在产品） 7,500.00')
    expect(text).not.toContain('6,887.00')
    expect(projectsApi.getProjects).toHaveBeenCalled()
  })

  it('界面不出现枚举原始值等英文内部标识', async () => {
    const wrapper = await mountView()
    const ledgerAction = actionButton(wrapper, '成本台账')
    expect(ledgerAction).toBeTruthy()
    await ledgerAction.trigger('click')
    await flushPromises()

    const text = wrapper.text()
    for (const internalId of ['outsource_services', 'issue_materials', 'personal_advance',
      'hardware_no_invoice', 'project_cost_entry', 'amount_l1', 'posted', 'active', 'closed']) {
      expect(text).not.toContain(internalId)
    }
    expect(text).toContain('外包服务')
    expect(text).toContain('无票硬件（明细待核）')
    expect(text).toContain('已结转')
  })

  it('台账抽屉显示归集行来源（垫付单号）、批次与期末余额拆分', async () => {
    const wrapper = await mountView()
    await actionButton(wrapper, '成本台账').trigger('click')
    await flushPromises()

    expect(projectsApi.getProjectCostEntries).toHaveBeenCalledWith(1, undefined, testBinding)
    expect(projectsApi.getProjectTransfers).toHaveBeenCalledWith(1, testBinding)
    const text = wrapper.text()
    expect(text).toContain('个人垫付单 PA-2026-0025')
    expect(text).toContain('2026-06-30')
    expect(text).toContain('5,387.00')
    expect(text).toContain('生产成本期末余额拆分')
    expect(text).toContain('账面期末借方余额 5,387.00')
  })

  it('无票硬件行在台账上带「明细及票据待核」标记，且只给它单独结转入口', async () => {
    const wrapper = await mountView()
    await actionButton(wrapper, '成本台账').trigger('click')
    await flushPromises()

    const typeColumn = wrapper.findAll('.el-table-column-stub')
      .find(c => c.attributes('data-label') === '类型')
    expect(typeColumn).toBeTruthy()
    const cells = typeColumn.findAll('.cell').map(c => c.text())
    expect(cells[0]).toContain('无票硬件（明细待核）')
    expect(cells[0]).toContain('明细及票据待核')
    // 人工行不带待核标记
    expect(cells[1]).not.toContain('明细及票据待核')
    expect(wrapper.text()).toContain('「一批」只是金额汇总，不代表已核实台数')
  })

  it('总账未初始化与真实无候选、读取失败必须区分；待核不能建立关联',async()=>{
    projectsApi.getCollectableAdvances.mockResolvedValueOnce({total:0,items:[],ledger_state:'not_initialized',note:'总账尚未初始化，候选待核；不是已核实没有垫付。'})
    const wrapper=await mountView()
    await actionButton(wrapper,'关联已有硬件垫付').trigger('click');await flushPromises()
    expect(wrapper.text()).toContain('总账尚未初始化')
    expect(wrapper.text()).not.toContain('已核实暂时没有符合归集条件')
    await wrapper.vm.saveHardware()
    expect(projectsApi.createProjectCostEntry).not.toHaveBeenCalled()
    projectsApi.getCollectableAdvances.mockResolvedValueOnce({total:0,items:[],ledger_state:'ready',note:'已核实无候选'})
    await actionButton(wrapper,'关联已有硬件垫付').trigger('click');await flushPromises()
    expect(wrapper.text()).toContain('已核实暂时没有符合归集条件')
    wrapper.unmount()
  })
  it('「关联已有硬件垫付」入口按垫付单建立关联，金额不由前端另算', async () => {
    const wrapper = await mountView()
    projectsApi.createProjectCostEntry.mockResolvedValue({ entity_id: 11 })

    const hardwareAction = actionButton(wrapper, '关联已有硬件垫付')
    expect(hardwareAction).toBeTruthy()
    await hardwareAction.trigger('click')
    await flushPromises()
    expect(projectsApi.getCollectableAdvances).toHaveBeenCalled()

    // 已归集的垫付单不可选；未选时不把「空」显示成金额
    const options = wrapper.findAll('option')
    const disabled = options.filter(o => o.attributes('disabled') !== undefined)
    expect(disabled.map(o => o.text()).join('')).toContain('PA-2026-0024')
    expect(wrapper.text()).toContain('尚未选择垫付单')
    expect(wrapper.text()).not.toContain('已选垫付单金额：0.00')

    // 选中可关联那张后带出金额与凭证号
    const advanceField = wrapper.findAll('.ff').find(f => f.text().includes('垫付单'))
    expect(advanceField).toBeTruthy()
    await advanceField.find('select').setValue('25')
    await flushPromises()
    expect(wrapper.text()).toContain('已选垫付单金额')
    expect(wrapper.text()).toContain('5,387.00')
    expect(wrapper.text()).toContain('沿用该垫付单凭证')

    // 默认说明已写明暂称口径/暂估/待核，提交时金额与凭证不传
    const notesField = wrapper.findAll('.ff').find(f => f.text().includes('待核说明'))
    expect(notesField.find('textarea').element.value).toContain('暂称')
    expect(notesField.find('textarea').element.value).toContain('待核')

    await buttonByText(wrapper, '建立关联').trigger('click')
    await flushPromises()

    expect(projectsApi.createProjectCostEntry).toHaveBeenCalledTimes(1)
    const payload = projectsApi.createProjectCostEntry.mock.calls[0][0]
    expect(payload.project_id).toBe(1)
    expect(payload.entry_type).toBe('hardware_no_invoice')
    expect(payload.personal_advance_id).toBe(25)
    expect(payload.withholding_tax_amount).toBe('0.00')
    // 关键：界面不自己算金额、不传贷方通道、不传付款对象
    expect(payload.amount).toBeUndefined()
    expect(payload.channel).toBeUndefined()
    expect(payload.partner_id).toBeUndefined()
  })

  it('台账里「单独结转」只把这一行的 ID 与金额交给后端', async () => {
    const wrapper = await mountView()
    await actionButton(wrapper, '成本台账').trigger('click')
    await flushPromises()

    const single = actionButton(wrapper, '单独结转')
    expect(single).toBeTruthy()
    await single.trigger('click')
    await flushPromises()

    expect(projectsApi.transferProjectCost).toHaveBeenCalledWith({
      project_id: 1,
      transfer_date: today(),
      entry_ids: [11],
      expected_amount: 5387,
      notes: '无票硬件单独结转（明细及票据待核，说明见归集行）',
    }, testBinding)
  })

  it('归集行「凭证」列把沿用与新建分开写在同一个单元格里', async () => {
    const wrapper = await mountView()
    await actionButton(wrapper, '成本台账').trigger('click')
    await flushPromises()

    // 断言唯一承载元素：凭证列自己的文本，不靠整行/整页文本碰运气（同形文案会蒙过整行断言）
    const voucherColumn = wrapper.findAll('.el-table-column-stub')
      .find(c => c.attributes('data-label') === '凭证')
    expect(voucherColumn).toBeTruthy()
    expect(voucherColumn.findAll('.cell').map(c => c.text())).toEqual([
      '沿用个人垫付单凭证 #9',
      '本行新建凭证 #10',
    ])
    expect(wrapper.text()).toContain('写「沿用…凭证」的归集行不再重复过账')
  })

  it('新建项目提交项目名称与状态', async () => {
    const wrapper = await mountView()
    await buttonByText(wrapper, '新建项目').trigger('click')
    await nextTick()

    const nameField = wrapper.findAll('.ff').find(f => f.text().includes('项目名称'))
    expect(nameField).toBeTruthy()
    await nameField.find('input').setValue('临时工搬运项目')
    await buttonByText(wrapper, '保存').trigger('click')
    await flushPromises()

    expect(projectsApi.createProject).toHaveBeenCalledWith({
      name: '临时工搬运项目', status: 'active',
    })
  })

  it('发起完工结转按项目提交，结转日期必填', async () => {
    const wrapper = await mountView()
    await actionButton(wrapper, '发起结转').trigger('click')
    await nextTick()

    await buttonByText(wrapper, '确认结转').trigger('click')
    await flushPromises()

    expect(projectsApi.transferProjectCost).toHaveBeenCalledWith({
      project_id: 1, transfer_date: today(), notes: '',
    })
  })

  it('红冲结转批次把批次 ID 交给后端', async () => {
    const wrapper = await mountView()
    await actionButton(wrapper, '成本台账').trigger('click')
    await flushPromises()

    await actionButton(wrapper, '红冲').trigger('click')
    await flushPromises()

    expect(projectsApi.reverseProjectCostTransfer).toHaveBeenCalledWith({ transfer_id: 3, expected_project_id: 1 }, testBinding)
  })
})

const deferred = () => {
  let resolve
  const promise = new Promise(r => { resolve = r })
  return { promise, resolve }
}

const B_ENTRIES = {
  project_id: 2, total: 1, items: [{
    ...ENTRIES_BODY.items[1], id: 21, amount: 750, transferred: true,
    transfer_id: 13, voucher_ref: 31, voucher_label: '本行新建凭证 #31',
  }],
  totals: { collected_total: 750, transferred_total: 750, unclosed_amount: 0 },
}
const B_BATCHES = {
  project_id: 2, total: 1, items: [{
    ...TRANSFERS_BODY.items[0], id: 13, amount: 750, voucher_ref: 32,
    entries: [{ entry_id: 21, entry_type: 'labor', amount: 750 }],
  }],
  balance: { production_cost: {
    closing_debit_balance: 0,
    by_project: [{ project_id: 2, project_name: '外包安装项目',
      collected_total: 750, transferred_total: 750, unclosed_amount: 0 }],
  } },
}

describe('项目成本台账的项目和账套范围', () => {
  it('A迟到不能覆盖B；旧行的迟到确认不能红冲A，B真实操作须绑定B', async () => {
    const wrapper = await mountView()
    await actionButton(wrapper, '成本台账').trigger('click')
    await flushPromises()
    const staleBatch = wrapper.vm.transfers[0]
    const staleEntry = wrapper.vm.costEntries[0]
    const aEntries = deferred(), aBatches = deferred()
    projectsApi.getProjectCostEntries.mockReturnValueOnce(aEntries.promise).mockResolvedValue(B_ENTRIES)
    projectsApi.getProjectTransfers.mockReturnValueOnce(aBatches.promise).mockResolvedValue(B_BATCHES)
    await actionButton(wrapper, '成本台账').trigger('click')
    await actionButton(wrapper, '成本台账', 1).trigger('click')
    await flushPromises()
    expect(wrapper.vm.ledgerTarget.id).toBe(2)
    expect(wrapper.vm.transfers.map(row => row.id)).toEqual([13])
    expect(wrapper.find('.drawer-summary').text()).toContain('750.00')
    aEntries.resolve(ENTRIES_BODY)
    aBatches.resolve(TRANSFERS_BODY)
    await flushPromises()
    expect(wrapper.vm.transfers.map(row => row.id)).toEqual([13])
    expect(wrapper.find('.drawer-summary').text()).not.toContain('5,587.00')
    // 模拟切换项目之前已打开的确认对话框迟到触发（不能只靠按钮 disabled）。
    await wrapper.vm.handleReverseTransfer(staleBatch)
    await wrapper.vm.openSingleTransfer(staleEntry)
    expect(projectsApi.reverseProjectCostTransfer).not.toHaveBeenCalled()
    expect(projectsApi.transferProjectCost).not.toHaveBeenCalled()
    projectsApi.reverseProjectCostTransfer.mockResolvedValueOnce(transferResult(2, 13, 'reversed'))
    await actionButton(wrapper, '红冲').trigger('click')
    await flushPromises()
    expect(projectsApi.reverseProjectCostTransfer).toHaveBeenCalledTimes(1)
    expect(projectsApi.reverseProjectCostTransfer).toHaveBeenCalledWith({
      transfer_id: 13, expected_project_id: 2,
    }, testBinding)
    wrapper.unmount()
  })

  it('读取失败丢弃已显示的全部金额、凭证与动作；真实恢复才能重新操作', async () => {
    const wrapper = await mountView()
    await actionButton(wrapper, '成本台账').trigger('click')
    await flushPromises()
    const oldBatch = wrapper.vm.transfers[0]
    expect(wrapper.find('.drawer-summary').text()).toContain('5,587.00')
    projectsApi.getProjectTransfers.mockRejectedValueOnce(new Error('网络故障'))
    await wrapper.vm.loadLedger(1)
    await flushPromises()
    expect(wrapper.find('.drawer').text()).toContain('成本台账未核实')
    expect(wrapper.find('.drawer-summary').exists()).toBe(false)
    expect(wrapper.find('.drawer').text()).not.toContain('沿用个人垫付单凭证 #9')
    expect(actionButton(wrapper, '红冲')).toBeUndefined()
    await wrapper.vm.handleReverseTransfer(oldBatch)
    expect(projectsApi.reverseProjectCostTransfer).not.toHaveBeenCalled()
    await buttonByText(wrapper, '重新读取').trigger('click')
    await flushPromises()
    expect(wrapper.find('.drawer-summary').text()).toContain('5,587.00')
    expect(actionButton(wrapper, '红冲').element.disabled).toBe(false)
    wrapper.unmount()
  })

  it('同一次响应中的结转批次项目与当前归集项目不一致就拒绝发布', async () => {
    const wrapper = await mountView()
    projectsApi.getProjectCostEntries.mockResolvedValueOnce(B_ENTRIES)
    projectsApi.getProjectTransfers.mockResolvedValueOnce(TRANSFERS_BODY)
    await actionButton(wrapper, '成本台账', 1).trigger('click')
    await flushPromises()
    expect(wrapper.find('.drawer').text()).toContain('成本台账未核实')
    expect(wrapper.find('.drawer-summary').exists()).toBe(false)
    expect(actionButton(wrapper, '红冲')).toBeUndefined()
    expect(projectsApi.reverseProjectCostTransfer).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('切账立即撤销台账授权，旧账的迟到响应和确认都不能跨账执行', async () => {
    const pinia = createLedgerPinia()
    const wrapper = await mountView(pinia)
    await actionButton(wrapper, '成本台账').trigger('click')
    await flushPromises()
    const staleBatch = wrapper.vm.transfers[0]
    const pending = deferred()
    projectsApi.getProjectTransfers.mockReturnValueOnce(pending.promise)
    const oldLoad = wrapper.vm.loadLedger(1)
    useAccountStore(pinia).setCurrentAccount('2')
    await nextTick()
    expect(wrapper.vm.ledgerDrawerVisible).toBe(false)
    pending.resolve(TRANSFERS_BODY)
    await oldLoad
    await flushPromises()
    expect(wrapper.vm.ledgerTarget).toBeNull()
    expect(wrapper.find('.drawer-summary').exists()).toBe(false)
    await wrapper.vm.handleReverseTransfer(staleBatch)
    expect(projectsApi.reverseProjectCostTransfer).not.toHaveBeenCalled()
    wrapper.unmount()
  })
})

describe('硬件垫付原单候选读回',()=>{
  it.each([
    ['数量不符', {...COLLECTABLE_BODY,total:0}],
    ['重复原单', {...COLLECTABLE_BODY,items:[COLLECTABLE_BODY.items[0],COLLECTABLE_BODY.items[0]]}],
    ['缺原凭证', {...COLLECTABLE_BODY,items:[{...COLLECTABLE_BODY.items[0],voucher_ref:null},COLLECTABLE_BODY.items[1]]}],
    ['非数金额', {...COLLECTABLE_BODY,items:[{...COLLECTABLE_BODY.items[0],amount:null},COLLECTABLE_BODY.items[1]]}],
    ['已归集仍可选', {...COLLECTABLE_BODY,items:[{...COLLECTABLE_BODY.items[0],collected_entry_id:9},COLLECTABLE_BODY.items[1]]}],
  ])('拒绝%s，不能建立关联',async(_label,body)=>{
    projectsApi.getCollectableAdvances.mockResolvedValueOnce(body)
    const wrapper=await mountView()
    try{
      await actionButton(wrapper,'关联已有硬件垫付').trigger('click');await flushPromises()
      expect(wrapper.vm.$.setupState.hardwareCandidateState).toBe('error')
      await wrapper.vm.saveHardware()
      expect(projectsApi.createProjectCostEntry).not.toHaveBeenCalled()
    }finally{wrapper.unmount()}
  })
})
