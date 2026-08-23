import { describe, it, expect } from 'vitest'
import { getTaxRate, setTaxRate } from '../../src/utils/taxRateMemory'

// A4 税率记忆：按"账本+往来方"记住上次使用的税率（DS-1 单机部署，localStorage 足够）
describe('taxRateMemory', () => {
  it('存取税率', () => {
    setTaxRate(1, '老张', 0.01)
    expect(getTaxRate(1, '老张')).toBe(0.01)
  })

  it('不同账本互不干扰', () => {
    setTaxRate(1, '老张', 0.01)
    setTaxRate(2, '老张', 0.13)
    expect(getTaxRate(1, '老张')).toBe(0.01)
    expect(getTaxRate(2, '老张')).toBe(0.13)
  })

  it('不同往来方互不干扰', () => {
    setTaxRate(1, '老张', 0.01)
    setTaxRate(1, '李四', 0.13)
    expect(getTaxRate(1, '老张')).toBe(0.01)
    expect(getTaxRate(1, '李四')).toBe(0.13)
  })

  it('无记录返回 null，由表单自行兜底', () => {
    expect(getTaxRate(9, '陌生人')).toBeNull()
  })

  it('参数不全时安全返回 null / 忽略写入', () => {
    expect(getTaxRate(null, '老张')).toBeNull()
    expect(getTaxRate(1, '')).toBeNull()
    expect(getTaxRate(1, null)).toBeNull()
    setTaxRate(1, '', 0.05)
    expect(getTaxRate(1, '')).toBeNull()
  })

  it('非法税率值被拒绝存储', () => {
    setTaxRate(3, '王五', NaN)
    expect(getTaxRate(3, '王五')).toBeNull()
    setTaxRate(3, '王五', -0.5)
    expect(getTaxRate(3, '王五')).toBeNull()
    setTaxRate(3, '王五', 5) // >100% 不合理
    expect(getTaxRate(3, '王五')).toBeNull()
  })
})
