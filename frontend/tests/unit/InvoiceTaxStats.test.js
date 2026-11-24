import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import InvoiceTaxStats from '../../src/components/invoices/InvoiceTaxStats.vue'

describe('InvoiceTaxStats', () => {
  it('渲染三个统计卡片', () => {
    const wrapper = mount(InvoiceTaxStats, {
      props: { outputTax: 100, inputTax: 50, taxPayable: 50 }
    })
    expect(wrapper.text()).toContain('销项税额')
    expect(wrapper.text()).toContain('进项税额')
    expect(wrapper.text()).toContain('应纳税额')
  })

  it('金额使用 formatMoney 格式化', () => {
    const wrapper = mount(InvoiceTaxStats, {
      props: { outputTax: 1234.5, inputTax: 0, taxPayable: -100 }
    })
    expect(wrapper.text()).toContain('1,234.50')
  })

  it('缺值显示「—」，不折成 0.00（0 是真实税额，缺证不是 0）', () => {
    const wrapper = mount(InvoiceTaxStats)
    expect(wrapper.text()).not.toContain('0.00')
    expect(wrapper.text()).toContain('—')
  })

  it('真实 0 照常显示 0.00，与缺值区分', () => {
    const wrapper = mount(InvoiceTaxStats, {
      props: { outputTax: 0, inputTax: 0, taxPayable: 0 }
    })
    expect(wrapper.text()).toContain('0.00')
    expect(wrapper.text()).not.toContain('—')
  })
})
