import { describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia } from 'pinia'
import {fixtureLedger} from './ledgerScopeFixture'
import {previewVersionExport,exportVersion} from '../../src/api/reportVersions'
import ReportEvidencePanel from '../../src/components/ReportEvidencePanel.vue'

vi.mock('../../src/api/reportVersions', () => ({
  attachReportEvidence: vi.fn(), reviewReportEvidence: vi.fn(), declareReportSubmission: vi.fn(),
  recordReportArchive: vi.fn(), downloadReportEvidence: vi.fn(), previewVersionExport: vi.fn(),
  exportVersion: vi.fn(),
}))
// 组件经 enums store 间接引到 api/common.js，后者用 ...exportApi 展开默认导出；
// 只给具名导出会让 default 变 undefined 并抛错，所以默认导出也要给（空对象即可）。
vi.mock('../../src/api/export', () => ({ downloadBlob: vi.fn(), default: {} }))
vi.mock('../../src/utils/errorHandler', () => ({ handleError: () => ({ message: '资料处理失败' }) }))

const version = {
  id: 3, stale: false, evidence: [], confirmed_income_tax_paid: null,
  submission_status: 'user_declared', income_tax_submission_status: 'no_evidence',
  payment_status: 'no_evidence', payment_note: '仅列已核对缴款。',
  external_status_text: '资料已收到 / 外部状态待确认',
  posting_note: '本期存在应缴税款，显示待入账，不手工置位。',
  archive_note: '归档记录是人工登记的外部存储证据，不改变申报、缴款或入账状态。',
  status_chain: [
    { key: 'exported', label: '已导出', state: 'exported', detail: { count: 1, files: [{ filename: '报表.xls' }] } },
    { key: 'submitted', label: '已申报', state: 'declared', detail: { declarations: [{ submitted_on: '2026-10-23', submission_kind: 'financial_report' }] } },
    { key: 'receipt', label: '有回执', state: 'none', detail: {} },
    { key: 'paid', label: '已缴款', state: 'none', detail: {} },
    { key: 'posted', label: '已入账', state: 'pending', detail: { due: [{ amount: '100.00', tax_type: 'vat' }] } },
    { key: 'archived', label: '已归档', state: 'archived_with_difference', detail: { latest: { archived_on: '2026-10-25', storage_location: '归档盘/A' } } },
  ],
  archive_records: [{ evidence_id: 9, archived_on: '2026-10-25', storage_location: '归档盘/A', verification_result: 'mismatch', note: '缺页' }],
}

describe('报表证据面板六态', () => {
  it('六态独立显示，用户声明不说已受理，并显示 A14 待确认文案', () => {
    const wrapper = mount(ReportEvidencePanel, { props: { version }, global: { plugins: [createPinia()], stubs: {
      'el-button': { template: '<button><slot /></button>' }, 'el-input': true, 'el-table': true,
      'el-table-column': true, ReportEvidenceComparisons: true, ReportEvidenceReview: true,
    } } })
    expect(wrapper.get('[data-testid="status-exported"]').text()).toContain('已导出')
    expect(wrapper.get('[data-testid="status-submitted"]').text()).toContain('用户声明已报送，待外部确认')
    expect(wrapper.get('[data-testid="status-submitted"]').text()).not.toContain('已受理')
    expect(wrapper.get('[data-testid="status-receipt"]').text()).toContain('无回执')
    expect(wrapper.get('[data-testid="status-paid"]').text()).toContain('暂无缴款证明')
    expect(wrapper.get('[data-testid="status-posted"]').text()).toContain('待入账')
    expect(wrapper.get('[data-testid="status-posted"]').text()).toContain('应缴 100.00 元')
    expect(wrapper.get('[data-testid="status-archived"]').text()).toContain('有差异')
    expect(wrapper.get('[data-testid="external-status-text"]').text()).toBe('资料已收到 / 外部状态待确认')
    expect(wrapper.get('[data-testid="archive-records"]').text()).toContain('归档盘/A')
    expect(wrapper.text()).toContain('保存归档记录')
    wrapper.unmount()
  })
})

function previewPanel(){
  vi.clearAllMocks()
  const {pinia}=fixtureLedger()
  const w=mount(ReportEvidencePanel,{props:{version},global:{plugins:[pinia],stubs:{
    'el-button':{props:['disabled'],template:'<button :disabled="disabled"><slot/></button>'},
    'el-input':true,'el-table':true,'el-table-column':true,ReportEvidenceComparisons:true,ReportEvidenceReview:true,
  }}})
  return w
}
function button(w,label){return w.findAll('button').find(b=>b.text()===label)}
function choose(w,name='合成模板.xls'){
  const file=new File(['合成工作簿'],name,{type:'application/vnd.ms-excel'})
  w.vm.$.setupState.chooseTemplate({target:{files:[file]}})
  return file
}
it.each([6,undefined])('模板预检返回错/缺版本ID %s 不得呈现可导出',async(versionId)=>{
  const w=previewPanel()
  try{
    const file=choose(w)
    previewVersionExport.mockResolvedValueOnce({version_id:versionId,ready:true,fingerprint:'wrong-fingerprint',report:{account_id:11,precheck:{issues:[]}}})
    await w.vm.$.setupState.previewExport();await flushPromises()
    expect(previewVersionExport).toHaveBeenCalledWith(3,file,expect.objectContaining({_boundLedgerUid:'a'.repeat(32)}))
    expect(w.text()).not.toContain('模板已识别，可以导出')
    expect(button(w,'导出并保存版本文件').element.disabled).toBe(true)
    await w.vm.$.setupState.exportSaved()
    expect(exportVersion).not.toHaveBeenCalled()
    expect(w.find('[role="alert"]').exists()).toBe(true)
  }finally{w.unmount()}
})
it('实际同版本预检通过才可导出并携带原模板指纹',async()=>{
  const w=previewPanel()
  try{
    const file=choose(w)
    previewVersionExport.mockResolvedValueOnce({version_id:3,ready:true,fingerprint:'actual-version-3',report:{account_id:11,precheck:{issues:[]}}})
    await w.vm.$.setupState.previewExport();await flushPromises()
    expect(w.text()).toContain('模板已识别，可以导出')
    expect(button(w,'导出并保存版本文件').element.disabled).toBe(false)
    exportVersion.mockResolvedValueOnce({data:new Blob(['合成文件']),headers:{}})
    await w.vm.$.setupState.exportSaved()
    expect(exportVersion).toHaveBeenCalledWith(3,file,'actual-version-3',expect.objectContaining({_boundLedgerUid:'a'.repeat(32)}))
  }finally{w.unmount()}
})
it('切换版本后再返回原ID，旧模板预检不能恢复为可导出',async()=>{
  const w=previewPanel()
  try{
    choose(w)
    let resolve
    previewVersionExport.mockReturnValueOnce(new Promise(r=>{resolve=r}))
    const waiting=w.vm.$.setupState.previewExport()
    await w.setProps({version:{...version,id:6}})
    await w.setProps({version})
    choose(w,'另一个合成模板.xls')
    resolve({version_id:3,ready:true,fingerprint:'旧模板',report:{account_id:11,precheck:{issues:[]}}})
    await waiting;await flushPromises()
    expect(button(w,'导出并保存版本文件').element.disabled).toBe(true)
    expect(w.text()).not.toContain('模板已识别，可以导出')
    expect(exportVersion).not.toHaveBeenCalled()
  }finally{w.unmount()}
})

it('同版本但模板预检实际返回其他账套不能启用导出',async()=>{
  const w=previewPanel()
  try{
    choose(w)
    previewVersionExport.mockResolvedValueOnce({version_id:3,ready:true,fingerprint:'f'.repeat(64),
      report:{account_id:2,precheck:{issues:[]}}})
    await w.vm.$.setupState.previewExport();await flushPromises()
    expect(button(w,'导出并保存版本文件').element.disabled).toBe(true)
    await w.vm.$.setupState.exportSaved()
    expect(exportVersion).not.toHaveBeenCalled()
  }finally{w.unmount()}
})


const wirePreview={version_id:3,ready:true,fingerprint:'a'.repeat(64),report:{account_id:11,precheck:{issues:[]}}}
it.each(['ready','fingerprint','report','account_id','precheck','issues'])('预检真实合同缺%s时不得启用导出',async field=>{
  const w=previewPanel()
  try{
    choose(w)
    const drift=structuredClone(wirePreview)
    if(field==='account_id'||field==='precheck')delete drift.report[field]
    else if(field==='issues')delete drift.report.precheck.issues
    else delete drift[field]
    previewVersionExport.mockResolvedValueOnce(drift)
    await w.vm.$.setupState.previewExport();await flushPromises()
    expect(button(w,'导出并保存版本文件').element.disabled).toBe(true)
    expect(w.find('[role="alert"]').exists()).toBe(true)
    await w.vm.$.setupState.exportSaved()
    expect(exportVersion).not.toHaveBeenCalled()
  }finally{w.unmount()}
})
it('固定版本预检显示真实缺折旧问题并保留不可导出状态',async()=>{
  const message='缺少折旧流水：2026-07、2026-08、2026-09；请审阅资产并通过正式计提入口处理'
  for(const issue of [{code:'missing_depreciation',message},{code:'missing_depreciation'}]){
    const w=previewPanel()
    try{
      choose(w)
      previewVersionExport.mockResolvedValueOnce({...wirePreview,ready:false,report:{account_id:11,precheck:{issues:[issue]}}})
      await w.vm.$.setupState.previewExport();await flushPromises()
      expect(button(w,'导出并保存版本文件').element.disabled).toBe(true)
      const assertMessage=()=>expect(w.text()).toContain(message)
      if(issue.message)assertMessage()
      else expect(assertMessage).toThrow()
    }finally{w.unmount()}
  }
})
