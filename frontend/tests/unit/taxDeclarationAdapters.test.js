import { describe, expect, it, vi } from 'vitest'

vi.mock('../../src/api/index', () => ({
  default: { get: vi.fn(), post: vi.fn() },
}))

import { fromSurchargeDetail, toSurchargePayload } from '../../src/api/taxDeclaration'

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

  it('兼容业务键与 surcharge_ 汇总键，但不补默认值', () => {
    expect(fromSurchargeDetail({
      urban_construction_tax: '2.00',
      surcharge_education_surcharge: '3.00',
    })).toEqual({
      urban_construction_tax: 2,
      education_surcharge: 3,
      local_education_surcharge: null,
    })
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
