import { createLedgerPinia } from '../support/ledger-pinia'
import { describe, expect, it, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import CWBBXQYKJZZ from '../../src/components/CWBBXQYKJZZ.vue'
import financeApi from '../../src/api/finance'
import exportApi from '../../src/api/export'

vi.mock('../../src/api/finance', () => ({
  default: { getCWBBXQYKJZZ: vi.fn() },
}))

vi.mock('../../src/api/export',()=>({default:{previewCWBBTemplate:vi.fn(),exportCWBBXQYKJZZ:vi.fn()},downloadBlob:vi.fn()}))

const payload = {
  account_id:1,
  report_type: 'monthly',
  period_start: '2026-09-01',
  period_end: '2026-09-30',
  balance_sheet: [
    { line_no: 4, name: '应收账款', end_amount: 0, start_amount: 0 },
  ],
  income_statement: [
    { line_no: 1, name: '一、营业收入', period_amount: 1000, cumulative_amount: 1000, prior_amount: 0 },
  ],
  cash_flow_statement: [
    { line_no: 1, name: '销售产成品、商品、提供劳务收到的现金', period_amount: 1000, cumulative_amount: 1000, prior_amount: 0 },
  ],
}

const ReportTraceDrawerStub = {
  name: 'ReportTraceDrawer',
  props: ['modelValue', 'params'],
  template: '<div class="drawer-stub" />',
}

function render() {
  return mount(CWBBXQYKJZZ, {
    props:{date:'2026-09-30'},
    global: {
      plugins: [createLedgerPinia(), ElementPlus],
      stubs: {
        ReportVersionPanel: true,
        TaxTemplatePreview: true,
        ReportTraceDrawer: ReportTraceDrawerStub,
      },
    },
  })
}

beforeEach(() => {
  financeApi.getCWBBXQYKJZZ.mockReset().mockResolvedValue(payload)
  exportApi.previewCWBBTemplate.mockReset();exportApi.exportCWBBXQYKJZZ.mockReset()
})

describe('报表页金额下钻入口', () => {
  it('表格视图金额是按钮，零金额行也可打开抽屉并带行次/列/锚点', async () => {
    const wrapper = render()
    await flushPromises()
    wrapper.vm.viewMode = 'table'
    await flushPromises()

    const buttons = wrapper.findAll('.cwbb-amount-link')
    expect(buttons.length).toBeGreaterThanOrEqual(3)
    expect(buttons[0].element.tagName).toBe('BUTTON')
    expect(buttons[0].attributes('aria-label')).toContain('应收账款')

    await buttons[0].trigger('click')
    const drawer = wrapper.findComponent(ReportTraceDrawerStub)
    expect(drawer.props('modelValue')).toBe(true)
    expect(drawer.props('params')).toMatchObject({
      anchor_key: 'monthly:2026-09-01:2026-09-30',
      statement: 'balance_sheet',
      line: 'BS-4',
      column: 'end_amount',
    })
    wrapper.unmount()
  })

  it('利润表和现金流量表的金额也能打开同一个抽屉', async () => {
    const wrapper = render()
    await flushPromises()
    wrapper.vm.viewMode = 'table'
    await flushPromises()

    const incomeButton = wrapper.findAll('.cwbb-amount-link').find(button =>
      button.attributes('aria-label')?.includes('营业收入'))
    await incomeButton.trigger('click')
    const drawer = wrapper.findComponent(ReportTraceDrawerStub)
    expect(drawer.props('params')).toMatchObject({
      statement: 'income_statement', line: 'IS-1', column: 'period_amount',
    })

    const cashButton = wrapper.findAll('.cwbb-amount-link').find(button =>
      button.attributes('aria-label')?.includes('销售产成品'))
    await cashButton.trigger('click')
    expect(drawer.props('params')).toMatchObject({
      statement: 'cash_flow_statement', line: 'CF-1', column: 'period_amount',
    })
    wrapper.unmount()
  })
})

describe('真实底层核对回执与旧期失效', () => {
  it('只展示真实回执的各窗状态，缺证明确未验证，刷新不沿用上一期', async () => {
    financeApi.getCWBBXQYKJZZ.mockResolvedValueOnce({
      ...payload, prepared_fingerprint: 'first-report',
      _reconciliation: {
        balance_sheet: {
          end: { summary: { status: 'partial_verified' } },
          start: { summary: { status: 'unverified' }, unverified_reason: '年初窗口未独立验证' },
        },
        income_statement: { period: { summary: { status: 'mismatch_found' } } },
        cash_flow_statement: { period: { summary: { status: 'all_verified_matched' } } },
      },
    })
    const wrapper = render()
    await flushPromises()
    let summary = wrapper.get('[data-testid="reconcile-summary"]').text()
    expect(summary).toContain('底层取数对账（不等于模板全行核对）')
    expect(summary).toContain('年初窗口未独立验证')
    expect(summary).toContain('对账发现差异')
    expect(summary).toContain('部分验证通过（其余未独立验证）')
    expect(summary).not.toContain('对账通过（全部独立验证）')
    financeApi.getCWBBXQYKJZZ.mockResolvedValueOnce({
      ...payload, period_start: '2026-12-01', period_end: '2026-12-31',
      prepared_fingerprint: 'next-report',
    })
    wrapper.vm.reportDate = '2026-12-31'
    await flushPromises()
    summary = wrapper.get('[data-testid="reconcile-summary"]').text()
    expect(summary).not.toContain('年初窗口未独立验证')
    expect(summary).not.toContain('对账发现差异')
    expect(summary.match(/未验证，不能当作通过/g)).toHaveLength(3)
    wrapper.unmount()
  })
})

describe('真实报表账户和所属期间必须匹配请求',()=>{
  const button=(w,label)=>w.findAll('button').find(b=>b.text()===label)
  const wrongs=[['错账',{account_id:2}],['错期',{period_start:'2026-08-01',period_end:'2026-08-31'}],
    ['错报表类型',{report_type:'annual'}]]
  it.each(wrongs)('读回%s不展示错误报表及原件下钻',async(_name,change)=>{
    financeApi.getCWBBXQYKJZZ.mockResolvedValueOnce({...payload,...change})
    const w=render()
    try{
      await flushPromises()
      expect(w.vm.$.setupState.data).toBeNull()
      expect(w.find('[role="alert"]').exists()).toBe(true)
      expect(w.findAll('.cwbb-amount-link')).toHaveLength(0)
    }finally{w.unmount()}
  })
  it.each(wrongs)('模板预检%s不替换当前报表也不能导出',async(_name,change)=>{
    const w=render(),file=new File(['合成模板'],'合成模板.xls')
    try{
      await flushPromises()
      w.vm.$.setupState.templateFile=file;await flushPromises()
      exportApi.previewCWBBTemplate.mockResolvedValueOnce({ready:true,report:{...payload,...change},
        template:{filename:file.name,sheets:[]},gate:{blockers:[]},fingerprint:'wrong'})
      await button(w,'模板预检').trigger('click');await flushPromises()
      expect(exportApi.previewCWBBTemplate).toHaveBeenCalledTimes(1)
      expect(w.vm.$.setupState.templatePreview).toBeNull()
      expect(w.vm.$.setupState.data).toMatchObject(payload)
      expect(button(w,'导出已核对文件').element.disabled).toBe(true)
      await w.vm.$.setupState.exportXls()
      expect(exportApi.exportCWBBXQYKJZZ).not.toHaveBeenCalled()
    }finally{w.unmount()}
  })
  it('明确选择季度中日，真实完整季度回读和同模板预检可导出',async()=>{
    const w=render(),file=new File(['合成模板'],'合成模板.xls')
    try{
      await flushPromises()
      const quarter={...payload,report_type:'quarterly',period_start:'2026-07-01',period_end:'2026-09-30'}
      financeApi.getCWBBXQYKJZZ.mockImplementation(async(type,date)=>type==='quarterly'?quarter:payload)
      w.vm.reportType='quarterly';w.vm.reportDate='2026-08-17';await flushPromises()
      expect(w.vm.$.setupState.data).toEqual(quarter)
      w.vm.$.setupState.templateFile=file;await flushPromises()
      exportApi.previewCWBBTemplate.mockResolvedValueOnce({ready:true,report:quarter,
        template:{filename:file.name,sheets:[]},gate:{blockers:[]},fingerprint:'actual'})
      await button(w,'模板预检').trigger('click');await flushPromises()
      expect(exportApi.previewCWBBTemplate).toHaveBeenCalledTimes(1)
      expect(button(w,'导出已核对文件').element.disabled).toBe(false)
      exportApi.exportCWBBXQYKJZZ.mockResolvedValueOnce({data:new Blob(['合成文件']),headers:{}})
      await button(w,'导出已核对文件').trigger('click');await flushPromises()
      expect(exportApi.exportCWBBXQYKJZZ).toHaveBeenCalledWith('quarterly','2026-08-17',file,'actual',
        expect.objectContaining({_boundAccountId:'1'}))
    }finally{w.unmount()}
  })
})
