import { describe, it, expect, vi, beforeEach } from 'vitest'

vi.mock('../../src/api/index', () => ({
  default: { post: vi.fn(), get: vi.fn() },
}))

import api from '../../src/api/index'
import { monthClose } from '../../src/api/finance'

// 月结确认位由前端显式给出，不再依赖后端 require_confirm=false 默认值。
describe('月结 API 的 require_confirm 显式化', () => {
  beforeEach(() => vi.resetAllMocks())

  it('默认显式传 true，不吃后端默认值', async () => {
    api.post.mockResolvedValue({ status: 'ok' })
    await monthClose('2026-06')
    expect(api.post).toHaveBeenCalledWith('/finance/month-close', {
      period: '2026-06',
      require_confirm: true,
    }, undefined)
  })

  it('只有针对项目成本确认后才传 false', async () => {
    api.post.mockResolvedValue({ status: 'ok' })
    await monthClose('2026-06', { requireConfirm: false })
    expect(api.post).toHaveBeenCalledWith('/finance/month-close', {
      period: '2026-06',
      require_confirm: false,
    }, undefined)
  })
})
