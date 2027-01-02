import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ElMessage, ElMessageBox } from 'element-plus'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia,setActivePinia } from 'pinia'
import { useAccountStore } from '../../src/stores/account'
import { useAuthStore } from '../../src/stores/auth'
import commonApi from '../../src/api/common'

vi.mock('../../src/api/taxDeclaration', async (importOriginal) => {
  const actual = await importOriginal()
  return {
    ...actual,
    getPendingDeclarations: vi.fn(),
    getDeclarations: vi.fn(),
    getDeclarationVersions: vi.fn(),
    declareSurcharge: vi.fn(),
    declareVAT: vi.fn(),
  }
})
vi.mock('../../src/composables/useAccountAwareData', () => ({
  useAccountAwareData: (load) => load(),
}))

import SurchargeDeclaration from '../../src/views/SurchargeDeclaration.vue'
import { getDeclarations, getPendingDeclarations,getDeclarationVersions,declareVAT,declareSurcharge } from '../../src/api/taxDeclaration'
import { elTableStub, elTableColumnStub } from '../support/elTableStub'

function fixturePinia(){
  const pinia=createPinia();setActivePinia(pinia)
  const account=useAccountStore();account.instanceId='fixture-instance';const auth=useAuthStore();auth.accessToken='fixture-only';auth.expiresAt=Date.now()+3600000;account.setAccounts([{id:11,ledger_uid:'a'.repeat(32),lifecycle_state:'active',lifecycle_revision:1,membership_generation:'workspace_admin'}]);account.setCurrentAccount(11)
  return pinia
}
const stubs = {
  'el-select':true,'el-option':true,
  'el-alert':{props:['title'],template:'<div>{{title}}<slot/></div>'},
  StatCards: true,
  PageHeader: { template: '<div><slot name="actions" /></div>' },
  FormGroup: { template: '<div><slot /></div>' },
  FormField: { props: ['label'], template: '<div><span>{{ label }}</span><slot /></div>' },
  AccountingTip: true,
  'el-card': { template: '<div><slot /><slot name="header" /></div>' },
  'el-dialog': { template: '<div class="stub-dialog"><slot /><slot name="footer" /></div>' },
  'el-form': { template: '<form><slot /></form>' },
  'el-input': {
    props: ['modelValue'],
    emits: ['update:modelValue'],
    template: '<input :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" />',
  },
  'el-input-number': {
    props: ['modelValue'],
    emits: ['update:modelValue'],
    template: '<input type="number" :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value === \'\' ? null : Number($event.target.value))" />',
  },
  'el-date-picker': true,
  'el-button': { template: '<button><slot /></button>' },
  'el-table': elTableStub,
  'el-table-column': elTableColumnStub,
  'el-tag': { template: '<span class="stub-tag"><slot /></span>' },
  'el-empty': true,
}

describe('附加税未申报空态', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.spyOn(commonApi,'getEnums').mockResolvedValue({
      values:{declaration_tax_type:['income_tax','surcharge','vat']},labels:{},
    })
    getPendingDeclarations.mockResolvedValue([{
      period: '2026-Q2',
      status: 'vat_declared',
      period_start: '2026-04-01',
      period_end: '2026-06-30',
      surcharge_declared: false,
    }])
    getDeclarations.mockResolvedValue([{id:7,period:'2026-Q2',vat_payable_l1:null,declared_vat_l1:null,surcharge_declared:false}])
    getDeclarationVersions.mockImplementation(async kind=>kind==='vat'?[{id:7,account_id:11,period:'2026-Q2',is_current:true,declared_vat_l1:null}]:[])
  })

  it('真实 _l1 响应经 API 适配后展示建议数、附加税与真实 0', async () => {
    getPendingDeclarations.mockResolvedValue([{
      period: '2026-Q2', status: 'surcharge_declared',
      period_start: '2026-04-01', period_end: '2026-06-30', surcharge_declared: true,
    }])
    getDeclarations.mockResolvedValue([{
      id:7,surcharge_declaration_id:8,period: '2026-Q2', vat_payable_l1: '30.00', declared_vat_l1: null,
      total_revenue_l1: '1000.00', surcharge_declared: true,
      urban_construction_tax_l1: '2.00', education_surcharge_l1: '0.00',
      local_education_surcharge_l1: '0.00', surcharge_total: '2.00',
      surcharge_declared_at: null, surcharge_verification_status: 'pending',
      surcharge_source_evidence: '', surcharge_notes: '',
      vat_declared_at: null, vat_source_evidence: '', vat_verification_status: 'pending',
    }])
    const wrapper = mount(SurchargeDeclaration, {
      global: { plugins: [fixturePinia()], stubs, directives: { loading: {} } },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('30.00')
    expect(wrapper.text()).toContain('2.00')
    expect(wrapper.text()).toContain('缺证待核')
    wrapper.unmount()
  })

  it('缺证金额显示 —，录入表单保持空白而不是预填 0', async () => {
    const wrapper = mount(SurchargeDeclaration, {
      global: { plugins: [fixturePinia()], stubs, directives: { loading: {} } },
    })
    await flushPromises()

    const cells = wrapper.findAll('.stub-row .stub-cell')
    // 列序：所属期间 / 申报表版本 / 日期范围 / 状态 / 增值税 / 城建税 / 教育费附加 / 地方教育附加 / 合计 / 申报日期 / 操作
    expect(cells[5].text()).toBe('—')
    expect(cells[6].text()).toBe('—')
    expect(cells[7].text()).toBe('—')
    expect(cells[8].text()).toBe('—')

    const entryButton = wrapper.findAll('button').find(button => button.text() === '录入附加税')
    expect(entryButton).toBeTruthy()
    await entryButton.trigger('click')
    await flushPromises()
    expect(wrapper.vm.editForm.vat_declaration_id).toBeNull()
    expect(getDeclarationVersions).toHaveBeenCalledTimes(2)
    expect(getDeclarationVersions.mock.calls.map(args=>args[0])).toEqual(['vat','surcharge'])
    expect(getDeclarationVersions.mock.calls.map(args=>String(args[2]._boundAccountId))).toEqual(['11','11'])
    expect(wrapper.vm.vatBasisVersions.map(row=>row.id)).toEqual([7])
    const surchargeDialog = wrapper.findAll('.stub-dialog').find(dialog => dialog.text().includes('城建税'))
    expect(surchargeDialog).toBeTruthy()
    const amountInputs = surchargeDialog.findAll('input[type="number"]')
    expect(amountInputs).toHaveLength(3)
    expect(amountInputs.map(input => input.element.value)).toEqual(['', '', ''])
  })

  it.each([['vat',false],['vat',true],['surcharge',false],['surcharge',true]])(
    '更正%s按实际原版本预填并只核真实新版本；错误业务别名不能冒充原回执（冲突=%s）',
    async(kind,conflict)=>{
      const vat={id:7,account_id:11,period:'2026-Q2',is_current:true,vat_payable_l1:30,declared_vat_l1:0}
      const surcharge={id:8,account_id:11,period:'2026-Q2',is_current:true,vat_declaration_id:7,
        urban_construction_tax_l1:0,education_surcharge_l1:1.25,local_education_surcharge_l1:null}
      getPendingDeclarations.mockResolvedValue([{period:'2026-Q2',status:'surcharge_declared',
        period_start:'2026-04-01',period_end:'2026-06-30',surcharge_declared:true}])
      getDeclarations.mockResolvedValue([{...vat,surcharge_declaration_id:8,surcharge_declared:true,
        urban_construction_tax_l1:0,education_surcharge_l1:1.25,local_education_surcharge_l1:null,surcharge_total:1.25}])
      let history={vat:[vat],surcharge:[surcharge]}
      getDeclarationVersions.mockImplementation(async type=>history[type])
      const old=kind==='vat'?vat:surcharge
      const next={...old,id:9,supersedes_id:old.id,declared_at:'2026-07-15T00:00:00',
        source_evidence:'合成实际更正回执',revision_reason:'合成更正原因'}
      if(kind==='vat'){
        next.declared_vat_l1=conflict?12.35:12.34
        // An extra presentation alias must not override the actual raw value.
        if(conflict)next.vat_declared=12.34
      }else{
        next.urban_construction_tax_l1=conflict?0.01:0
        next.local_education_surcharge_l1=0
        if(conflict)next.urban_construction_tax=0
      }
      const write=kind==='vat'?declareVAT:declareSurcharge
      write.mockImplementationOnce(async()=>{
        history={...history,[kind]:[{...old,is_current:false},next]}
        return {ok:true,data:{id:next.id}}
      })
      const confirm=vi.spyOn(ElMessageBox,'confirm').mockResolvedValue()
      const success=vi.spyOn(ElMessage,'success').mockImplementation(()=>{})
      const warning=vi.spyOn(ElMessage,'warning').mockImplementation(()=>{})
      const wrapper=mount(SurchargeDeclaration,{
        global:{plugins:[fixturePinia()],stubs,directives:{loading:{}}}
      })
      try{
        await flushPromises()
        if(kind==='vat'){
          await wrapper.vm.openVatDeclare(wrapper.vm.tableData[0]);await flushPromises()
          expect(wrapper.vm.vatForm.vat_declared).toBe(0)
          expect(wrapper.vm.vatForm.expected_current_id).toBe(7)
          Object.assign(wrapper.vm.vatForm,{vat_declared:12.34,declared_at:'2026-07-15',
            source_evidence:next.source_evidence,revision_reason:next.revision_reason})
          await wrapper.vm.handleVatSave()
          expect(confirm.mock.calls[0][0]).toContain('原活动事实 #7：0')
          expect(write).toHaveBeenCalledWith('2026-Q2',expect.objectContaining({vat_declared:12.34,
            expected_current_id:7,source_evidence:next.source_evidence}),true,expect.objectContaining({_boundAccountId:'11'}))
        }else{
          await wrapper.vm.openEdit(wrapper.vm.tableData[0]);await flushPromises()
          expect(wrapper.vm.editForm).toMatchObject({urban_construction_tax:0,education_surcharge:1.25,
            local_education_surcharge:null,expected_current_id:8,vat_declaration_id:null})
          expect(wrapper.vm.vatBasisVersions[0]).toMatchObject({id:7,vat_declared:0})
          Object.assign(wrapper.vm.editForm,{local_education_surcharge:0,vat_declaration_id:7,declared_at:'2026-07-15',
            source_evidence:next.source_evidence,revision_reason:next.revision_reason})
          await wrapper.vm.handleSave()
          expect(write).toHaveBeenCalledWith('2026-Q2',expect.objectContaining({expected_current_id:8,
            vat_declaration_id:7,urban_construction_tax:0,education_surcharge:1.25,local_education_surcharge:0}),
            expect.objectContaining({_boundAccountId:'11'}))
        }
        expect(write).toHaveBeenCalledTimes(1)
        if(conflict){
          expect(success).not.toHaveBeenCalled()
          expect(warning).toHaveBeenCalledWith(expect.stringContaining('真实版本尚未核实'))
        }else{
          expect(success).toHaveBeenCalledWith(expect.stringContaining('本地申报事实版本 #9'))
        }
      }finally{
        wrapper.unmount();confirm.mockRestore();success.mockRestore();warning.mockRestore()
      }
    }
  )

  it.each(['vat','surcharge'])(
    '%s保存资格在初始未打开原版本、同账重开和真实切账后重新按实际原版本与当前授权计算',
    async(kind)=>{
      const pinia=fixturePinia(),account=useAccountStore(pinia),first=account.accounts[0]
      account.setAccounts([first,{id:12,ledger_uid:'b'.repeat(32),lifecycle_state:'active',
        lifecycle_revision:1,membership_generation:'workspace_admin'}])
      const source=(aid,type)=>({id:(aid===11?0:100)+(type==='vat'?7:8),account_id:aid,
        period:'2026-Q2',is_current:true,
        ...(type==='vat'?{vat_payable_l1:30,declared_vat_l1:0}:{vat_declaration_id:(aid===11?7:107),
          urban_construction_tax_l1:0,education_surcharge_l1:1.25,local_education_surcharge_l1:0})})
      getPendingDeclarations.mockResolvedValue([{period:'2026-Q2',status:'surcharge_declared',
        period_start:'2026-04-01',period_end:'2026-06-30',surcharge_declared:true}])
      getDeclarations.mockImplementation(async scope=>{
        const aid=Number(scope._boundAccountId),vat=source(aid,'vat'),surcharge=source(aid,'surcharge')
        return [{...vat,surcharge_declaration_id:surcharge.id,surcharge_declared:true,
          urban_construction_tax_l1:0,education_surcharge_l1:1.25,local_education_surcharge_l1:0,surcharge_total:1.25}]
      })
      getDeclarationVersions.mockImplementation(async (type,period,scope)=>[source(Number(scope._boundAccountId),type)])
      const confirm=vi.spyOn(ElMessageBox,'confirm').mockResolvedValue()
      const wrapper=mount(SurchargeDeclaration,{global:{plugins:[pinia],stubs,directives:{loading:{}}}})
      try{
        await flushPromises()
        const vm=wrapper.vm,isVat=kind==='vat'
        const canSave=()=>Boolean(isVat?vm.canSaveVat:vm.canSaveSurcharge)
        const form=()=>isVat?vm.vatForm:vm.editForm
        const open=async aid=>{
          if(isVat)await vm.openVatDeclare(vm.tableData[0])
          else await vm.openEdit(vm.tableData[0])
          await flushPromises()
          expect(form().expected_current_id).toBe(source(aid,kind).id)
          expect(form().source_evidence).toBe('')
          expect(canSave()).toBe(false)
          Object.assign(form(),{source_evidence:'合成已核原件',revision_reason:'实际更正依据',
            ...(isVat?{vat_declared:0}:{vat_declaration_id:source(aid,'vat').id})})
          await flushPromises()
          expect(canSave()).toBe(true)
        }
        // The test dialog slots stay mounted, as real ElementPlus dialogs do
        // after first open unless destroy-on-close is explicitly set.
        expect(canSave()).toBe(false)
        await open(11)
        if(isVat)vm.vatDialogVisible=false
        else vm.dialogVisible=false
        await flushPromises()
        await open(11)
        // Changing ledger clears the real scope. The old form, even if its
        // fields were complete, cannot confirm or dispatch in the new ledger.
        account.setCurrentAccount(12)
        await flushPromises()
        expect(canSave()).toBe(false)
        expect(vm.vatDialogVisible).toBe(false)
        expect(vm.dialogVisible).toBe(false)
        if(isVat)await vm.handleVatSave()
        else await vm.handleSave()
        expect(confirm).not.toHaveBeenCalled()
        expect(declareVAT).not.toHaveBeenCalled()
        expect(declareSurcharge).not.toHaveBeenCalled()
        await open(12)
        expect(getDeclarationVersions.mock.lastCall[2]._boundAccountId).toBe('12')
      }finally{
        wrapper.unmount();confirm.mockRestore()
      }
    }
  )

  it('缺 VAT 申报税种不拿所得税或附加税替代，也不打开编辑',async()=>{
    commonApi.getEnums.mockResolvedValueOnce({values:{declaration_tax_type:['surcharge','income_tax']},labels:{}})
    const wrapper=mount(SurchargeDeclaration,{
      global:{plugins:[fixturePinia()],stubs,directives:{loading:{}}},
    })
    await flushPromises()
    const entry=wrapper.findAll('button').find(button=>button.text()==='录入附加税')
    expect(entry).toBeTruthy()
    await entry.trigger('click')
    await flushPromises()
    expect(getDeclarationVersions).not.toHaveBeenCalled()
    expect(wrapper.vm.dialogVisible).toBe(false)
    expect(wrapper.vm.vatBasisVersions).toEqual([])
    wrapper.unmount()
  })

  it('原申报版本属于另一本账时不打开编辑或选中凭证',async()=>{
    getDeclarationVersions.mockImplementation(async kind=>kind==='vat'
      ?[{id:7,account_id:12,period:'2026-Q2',is_current:true,declared_vat_l1:30}]:[])
    const wrapper=mount(SurchargeDeclaration,{
      global:{plugins:[fixturePinia()],stubs,directives:{loading:{}}},
    })
    await flushPromises()
    const entry=wrapper.findAll('button').find(button=>button.text()==='录入附加税')
    expect(entry).toBeTruthy()
    await entry.trigger('click')
    await flushPromises()
    expect(getDeclarationVersions).toHaveBeenCalledTimes(2)
    expect(wrapper.vm.dialogVisible).toBe(false)
    expect(wrapper.vm.vatBasisVersions).toEqual([])
    wrapper.unmount()
  })


  it.each(['vat','surcharge'].flatMap(kind=>[
    ['缺成功事实',{data:{id:9}},false],
    ['失败信封',{ok:false,data:{id:9}},false],
    ['缺版本编号',{ok:true,data:{}},false],
    ['文本编号',{ok:true,data:{id:'9'}},false],
    ['布尔编号',{ok:true,data:{id:true}},false],
    ['零编号',{ok:true,data:{id:0}},false],
    ['其他真实原次',{ok:true,data:{id:99}},false],
    ['正确已成为历史的重放',{ok:true,data:{id:9,replayed:true}},true],
  ].map(test=>[kind,...test])))(
    '%s实际组件：%s不得冒充当前已核实版本',async(kind,_label,receipt,historical)=>{
      const vat={id:7,account_id:11,period:'2026-Q2',is_current:true,vat_payable_l1:30,declared_vat_l1:0}
      const surcharge={id:8,account_id:11,period:'2026-Q2',is_current:true,vat_declaration_id:7,
        urban_construction_tax_l1:0,education_surcharge_l1:1.25,local_education_surcharge_l1:0}
      getPendingDeclarations.mockResolvedValue([{period:'2026-Q2',status:'surcharge_declared',
        period_start:'2026-04-01',period_end:'2026-06-30',surcharge_declared:true}])
      getDeclarations.mockResolvedValue([{...vat,surcharge_declaration_id:8,surcharge_declared:true,
        urban_construction_tax_l1:0,education_surcharge_l1:1.25,local_education_surcharge_l1:0,surcharge_total:1.25}])
      let history={vat:[vat],surcharge:[surcharge]}
      getDeclarationVersions.mockImplementation(async type=>history[type])
      const old=kind==='vat'?vat:surcharge
      const next={...old,id:9,supersedes_id:old.id,is_current:!historical,declared_at:'2026-07-15T00:00:00',
        source_evidence:'合成真实更正依据',revision_reason:'合成实际更正原因'}
      if(kind==='vat')next.declared_vat_l1=12.34
      else next.urban_construction_tax_l1=0.25
      const write=kind==='vat'?declareVAT:declareSurcharge
      write.mockImplementationOnce(async()=>{
        history={...history,[kind]:[{...old,is_current:false},next,
          ...(historical?[{...next,id:10,supersedes_id:9,is_current:true}]:[])]}
        return receipt
      })
      const confirm=vi.spyOn(ElMessageBox,'confirm').mockResolvedValue()
      const success=vi.spyOn(ElMessage,'success').mockImplementation(()=>{})
      const warning=vi.spyOn(ElMessage,'warning').mockImplementation(()=>{})
      const wrapper=mount(SurchargeDeclaration,{global:{plugins:[fixturePinia()],stubs,directives:{loading:{}}}})
      try{
        await flushPromises()
        const vm=wrapper.vm
        if(kind==='vat'){
          await vm.openVatDeclare(vm.tableData[0])
          Object.assign(vm.vatForm,{vat_declared:12.34,declared_at:'2026-07-15',source_evidence:next.source_evidence,
            revision_reason:next.revision_reason})
          await vm.handleVatSave()
        }else{
          await vm.openEdit(vm.tableData[0])
          Object.assign(vm.editForm,{vat_declaration_id:7,urban_construction_tax:0.25,declared_at:'2026-07-15',
            source_evidence:next.source_evidence,revision_reason:next.revision_reason})
          await vm.handleSave()
        }
        expect(write).toHaveBeenCalledTimes(1)
        expect(success).not.toHaveBeenCalled()
        expect(warning).toHaveBeenCalledWith(expect.stringContaining(historical?'已保存为历史':'真实版本尚未核实'))
      }finally{
        wrapper.unmount();confirm.mockRestore();success.mockRestore();warning.mockRestore()
      }
    })
})
