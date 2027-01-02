import { describe, expect, it, vi } from 'vitest'

vi.mock('../../src/api/index', () => ({
  default: { get: vi.fn(), post: vi.fn() },
}))

import {
  fromSurchargeDetail, toSurchargePayload, fromVatDeclarationRow, fromRegistrationRow,
  fromRegistrationRows, fromVatDeclarationRows, fromDeclarationVersionRow, declareVAT, declareSurcharge, declareIncomeTax,
} from '../../src/api/taxDeclaration'
import { DecodeError } from '../../src/composables/readResource'
import api from '../../src/api/index'
import { findSavedDeclarationVersion } from '../../src/composables/useTaxVersionScope'

describe('附加税字段适配器', () => {
  it('缺证字段保持 null，不冒充真实 0', () => {
    expect(fromSurchargeDetail({})).toEqual({
      urban_construction_tax: null,
      education_surcharge: null,
      local_education_surcharge: null,
    })
    expect(fromSurchargeDetail(null)).toBeNull()
  })

  it('显式 0 与缺值严格区分', () => {
    expect(fromSurchargeDetail({
      urban_construction_tax_l1: '0.00',
      education_surcharge_l1: null,
      local_education_surcharge_l1: '1.25',
    })).toEqual({
      urban_construction_tax: 0,
      education_surcharge: null,
      local_education_surcharge: 1.25,
    })
  })

  it('明细行与汇总行都是 _l1 字段名，同一条转换；缺键落 null 不猜值', () => {
    // 明细行（GET /tax/declarations）与汇总行（GET /tax/surcharge-declarations）
    // 携带同一组 _l1 字段；不再兜 business 键或 surcharge_ 前缀的旧写法——
    // 那是「按名字猜」的 fallback，猜错时会把缺值读成真实金额。
    expect(fromSurchargeDetail({
      id: 9, period: '2026-Q2', vat_payable_l1: '10.00',
      urban_construction_tax_l1: '2.00',
      education_surcharge_l1: '3.00',
      local_education_surcharge_l1: '0.00',
      total_l1: '5.00',
    })).toEqual({
      urban_construction_tax: 2,
      education_surcharge: 3,
      local_education_surcharge: 0,
    })
    // 业务键与 surcharge_ 前缀不是契约字段：出现也不读
    expect(fromSurchargeDetail({
      urban_construction_tax: '2.00',
      surcharge_education_surcharge: '3.00',
    })).toEqual({
      urban_construction_tax: null,
      education_surcharge: null,
      local_education_surcharge: null,
    })
  })

  it('明确原当前版本、修订事实及实际VAT原件ID进入同一请求，缺省不猜ID',()=>{
    expect(toSurchargePayload({period:'2026-Q2',expected_current_id:8,revision_reason:'真实更正原因',vat_declaration_id:7,
      urban_construction_tax:0,education_surcharge:0,local_education_surcharge:0,source_evidence:'真实回执'}))
      .toMatchObject({expected_current_id:8,revision_reason:'真实更正原因',vat_declaration_id:7,source_evidence:'真实回执',
        urban_construction_tax_l1:0,education_surcharge_l1:0,local_education_surcharge_l1:0})
  })
  it('写侧保留空值，让后端显式拒绝，不在前端猜 0', () => {
    expect(toSurchargePayload({
      period: '2026-Q2',
      urban_construction_tax: null,
      education_surcharge: 0,
      local_education_surcharge: null,
    })).toEqual({
      period: '2026-Q2',
      urban_construction_tax_l1: null,
      education_surcharge_l1: 0,
      local_education_surcharge_l1: null,
      notes: '',
      declared_at: null,
      source_evidence: '',
    })
  })
})

describe('VAT 申报行适配器', () => {
  it('系统建议与实际申报数各自保留，缺证是 null 不是 0', () => {
    const row = fromVatDeclarationRow({
      period: '2026-Q2',
      vat_payable_l1: '30.00',
      declared_vat_l1: null,
      total_revenue_l1: '1000.00',
      surcharge_declared: false,
      urban_construction_tax_l1: '2.00',
      education_surcharge_l1: '0.00',
      local_education_surcharge_l1: '0.00',
      surcharge_total: '2.00',
    })
    expect(row.vat_suggested).toBe(30)
    expect(row.vat_declared).toBeNull()
    expect(row.total_revenue).toBe(1000)
    expect(row.surcharge_declared).toBe(false)
    expect(row.surcharge_detail).toEqual({
      urban_construction_tax: 2,
      education_surcharge: 0,
      local_education_surcharge: 0,
    })
    expect(row.surcharge_total).toBe(2)
  })
})

describe('实际申报版本读取适配器', () => {
  const identity={id:7,account_id:11,period:'2026-Q2',is_current:true,supersedes_id:6,
    declared_at:'2026-07-15T00:00:00',source_evidence:'合成回执',revision_reason:'合成更正'}

  it('按实际VAT版本字段区分建议数、显式零、缺证，同时保留原版本身份',()=>{
    const raw={...identity,vat_payable_l1:30,declared_vat_l1:0,total_revenue_l1:null}
    const row=fromDeclarationVersionRow('vat',raw)
    expect(row).toMatchObject({...identity,vat_suggested:30,vat_declared:0,total_revenue:null})
    expect(row).not.toHaveProperty('surcharge_declared')
    expect(raw).not.toHaveProperty('vat_declared')
    expect(fromDeclarationVersionRow('vat',{...identity,vat_payable_l1:30,declared_vat_l1:null,vat_declared:99}))
      .toMatchObject({vat_suggested:30,vat_declared:null})
    expect(fromDeclarationVersionRow('vat',{...identity,vat_declared:99}).vat_declared).toBeNull()
  })

  it('附加税三项只取权威L1字段，保留真实VAT依据而不从总额或旧业务名猜值',()=>{
    const raw={...identity,vat_declaration_id:3,urban_construction_tax_l1:0,education_surcharge_l1:1.25,
      local_education_surcharge_l1:null,total_l1:1.25,local_education_surcharge:99}
    expect(fromDeclarationVersionRow('surcharge',raw)).toMatchObject({...identity,vat_declaration_id:3,
      urban_construction_tax:0,education_surcharge:1.25,local_education_surcharge:null})
    expect(fromDeclarationVersionRow('surcharge',{...identity,vat_declaration_id:3,total_l1:99,
      urban_construction_tax:99,education_surcharge:0})).toMatchObject({urban_construction_tax:null,
      education_surcharge:null,local_education_surcharge:null})
    const income={...identity,tax_supplement_l1:87.84}
    expect(fromDeclarationVersionRow('income_tax',income)).toBe(income)
  })
})

describe('税务列表适配器', () => {
  it('非数组响应显式报错，不折成空列表', () => {
    expect(() => fromRegistrationRows(null)).toThrow(DecodeError)
    expect(() => fromVatDeclarationRows({ rows: [] })).toThrow(DecodeError)
  })
})

describe('缴款登记行适配器', () => {
  it('_l1 字段翻成业务名，待核清单也翻成业务名（页面不再写第二份映射）', () => {
    const row = fromRegistrationRow({
      id: 7, tax_type: 'income_tax', tax_period: '2025',
      amount_l1: '87.76', declared_amount_l1: null,
      tax_office_query_date_l1: '2026-05-20',
      personal_payment_date_l1: null, payer_name_l1: '陈洪亮',
      unverified_fields: ['declared_amount_l1', 'personal_payment_date_l1'],
      verification_status: 'pending', status: 'registered',
    })
    expect(row.amount).toBe(87.76)
    expect(row.declared_amount).toBeNull()
    expect(row.tax_office_query_date).toBe('2026-05-20')
    expect(row.personal_payment_date).toBeNull()
    expect(row.payer_name).toBe('陈洪亮')
    expect(row.unverified_fields).toEqual(['declared_amount', 'personal_payment_date'])
  })
})


describe('申报三个实际API的写回执与权威版本回读',()=>{
  const facts={vat_declared:1,urban_construction_tax:1,education_surcharge:0,local_education_surcharge:0,
    declared_prepaid_cumulative:0,tax_supplement:1,actual_tax_payable:1,reduction_amount:0,special_business_prepaid:0,source_evidence:'合成实际依据'}
  it.each([
    ['增值税','/tax/declare',()=>declareVAT('2026-Q2',facts)],
    ['附加税','/tax/surcharge-declaration',()=>declareSurcharge('2026-Q2',facts)],
    ['企业所得税','/tax/income-tax-declaration',()=>declareIncomeTax('2026-Q2',facts)],
  ])('%s仅按成功信封的精确ID在实际版本列表匹配原次',async (_kind,path,call)=>{
    const history={id:7,is_current:false},current={id:8,is_current:true}
    api.post.mockResolvedValueOnce({ok:true,data:{id:7}})
    const result=await call()
    expect(api.post.mock.lastCall[0]).toBe(path)
    expect(findSavedDeclarationVersion([history,current],result)).toBe(history)
    for(const invalid of [{id:8},{ok:false,data:{id:8}},{ok:true,data:{id:'8'}},{ok:true,data:{id:0}},
      {ok:true,data:{id:99}},{ok:true,data:null}]){
      api.post.mockResolvedValueOnce(invalid)
      expect(findSavedDeclarationVersion([history,current],await call())).toBeNull()
    }
    expect(findSavedDeclarationVersion([current,{id:8}],{ok:true,data:{id:8}})).toBeNull()
  })
})
