import { describe, it, expect } from 'vitest'
import { getOrderTerminology, priceFieldFor } from '../../src/constants/terminology'

describe('订单类型价格配置（A1：销售选商品自动带售价）', () => {
  it('sale 类型自动带价已开启', () => {
    expect(getOrderTerminology('sale').autoFillPrice).toBe(true)
  })

  it('purchase 保持带采购价', () => {
    expect(getOrderTerminology('purchase').autoFillPrice).toBe(true)
    expect(priceFieldFor('purchase')).toBe('purchase_price')
  })

  it('priceFieldFor 按类型返回正确字段', () => {
    expect(priceFieldFor('sale')).toBe('sale_price')
    expect(priceFieldFor('purchase')).toBe('purchase_price')
  })
})
