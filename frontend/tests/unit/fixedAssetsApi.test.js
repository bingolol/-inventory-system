// FixedAssets API 封装层测试（#123 覆盖缺口 1：固定资产页测试双缺）
// 验证 6 个 API 方法的端点与参数拼装正确——此前固定资产页只有 qiaoyou 回放
// 在 API 层触达 batch-depreciate，本文件闭合最小覆盖。
import { describe, it, expect, vi, beforeEach } from 'vitest'

const calls = []
vi.mock('../../src/api/index', () => ({
  default: {
    get: vi.fn(async (url, config) => { calls.push(['get', url, config]); return { data: {} } }),
    post: vi.fn(async (url, body, config) => { calls.push(['post', url, body, config]); return { data: {} } }),
    put: vi.fn(async (url, body) => { calls.push(['put', url, body]); return { data: {} } }),
  },
}))

import {
  getFixedAssets, createFixedAsset, updateFixedAsset,
  disposeFixedAsset, depreciateFixedAsset, batchDepreciateFixedAssets,
} from '../../src/api/fixedAssets'

beforeEach(() => { calls.length = 0 })

describe('fixedAssets API 封装', () => {
  it('getFixedAssets 透传查询参数', async () => {
    await getFixedAssets({ page: 2 })
    expect(calls[0]).toEqual(['get', '/fixed-assets', { params: { page: 2 } }])
  })

  it('createFixedAsset POST 本体直传', async () => {
    const payload = { asset_code: 'FA-1', original_value: '5000' }
    await createFixedAsset(payload)
    expect(calls[0]).toEqual(['post', '/fixed-assets', payload, undefined])
  })

  it('updateFixedAsset PUT 到 id 路径', async () => {
    await updateFixedAsset(7, { name: '改名' })
    expect(calls[0][0]).toBe('put')
    expect(calls[0][1]).toBe('/fixed-assets/7')
  })

  it('disposeFixedAsset 走 dispose 端点且价格/日期在查询串', async () => {
    await disposeFixedAsset(7, '0', '2026-12-31')
    expect(calls[0][0]).toBe('post')
    expect(calls[0][1]).toBe('/fixed-assets/7/dispose')
    expect(calls[0][3].params).toEqual({ disposal_price: '0', disposal_date: '2026-12-31' })
  })

  it('正价处置只传明确选择的银行与冻结账套代际',async()=>{
    await disposeFixedAsset(7,100,'2026-06-10',5,{_boundLedgerRevision:3})
    expect(calls[0]).toEqual(['post','/fixed-assets/7/dispose',null,
      {_boundLedgerRevision:3,params:{disposal_price:100,disposal_date:'2026-06-10',bank_account_id:5}}])
  })
  it('depreciateFixedAsset 带 period 查询参数', async () => {
    await depreciateFixedAsset(7, '2026-06')
    expect(calls[0][1]).toBe('/fixed-assets/7/depreciate')
    expect(calls[0][3].params).toEqual({ period: '2026-06' })
  })

  it('batchDepreciateFixedAssets 走批量端点', async () => {
    await batchDepreciateFixedAssets('2026-06')
    expect(calls[0][1]).toBe('/fixed-assets/batch-depreciate')
    expect(calls[0][3].params).toEqual({ period: '2026-06' })
  })
})
