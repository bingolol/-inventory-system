import { describe, expect, it, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import { ElMessage } from 'element-plus'

vi.mock('../../src/api/invoices', () => ({
  default: { taxCheck: vi.fn() },
}))

import invoicesApi from '../../src/api/invoices'
import TaxReport from '../../src/views/TaxReport.vue'

const stubs = {
  AccountingTip: true,
  VATReportSection: true,
  IncomeTaxReportSection: true,
  FlowGuidance: true,
  FormGroup: { template: '<div><slot /></div>' },
  'el-card': { template: '<div><slot name="header" /><slot /></div>' },
  'el-tabs': { template: '<div><slot /></div>' },
  'el-tab-pane': { template: '<div><slot /></div>' },
  'el-dialog': { template: '<div><slot /><slot name="footer" /></div>' },
  'el-form': { template: '<form><slot /></form>' },
  'el-form-item': { template: '<div><slot /></div>' },
  'el-date-picker': true,
  'el-input': true,
  'el-button': { template: '<button><slot /></button>' },
}

async function mountTaxReport() {
  const pinia = createPinia()
  setActivePinia(pinia)
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:p(.*)*', component: { template: '<div />' } }],
  })
  await router.push('/tax-report')
  const wrapper = mount(TaxReport, { global: { plugins: [pinia, router], stubs } })
  await flushPromises()
  return wrapper
}

beforeEach(() => {
  vi.clearAllMocks()
})

describe('税务核对错误提示（#433）', () => {
  it('核对请求被取消时不写错误状态也不弹错误提示', async () => {
    invoicesApi.taxCheck.mockRejectedValue({ code: 'ERR_CANCELED', name: 'CanceledError', message: 'canceled', config: {} })
    const errorSpy = vi.spyOn(ElMessage, 'error').mockImplementation(() => {})
    const warningSpy = vi.spyOn(ElMessage, 'warning').mockImplementation(() => {})
    const wrapper = await mountTaxReport()
    const state = wrapper.vm.$.setupState
    await state.handleTaxCheck()
    await flushPromises()
    expect(errorSpy).not.toHaveBeenCalled()
    expect(warningSpy).not.toHaveBeenCalled()
    expect(state.taxCheckError).toBe('')
    expect(state.taxChecking).toBe(false)
    errorSpy.mockRestore()
    warningSpy.mockRestore()
    wrapper.unmount()
  })

  it('核对业务失败时经统一错误解析：只弹一次并使用后端消息', async () => {
    invoicesApi.taxCheck.mockRejectedValue({
      response: {
        status: 422,
        data: {
          error: {
            code: 'VALIDATION_ERROR',
            message: '核对参数不正确',
            action: 'none',
            action_data: {},
            data: { fields: ['period'] },
            ai_instruction: '',
          },
        },
      },
    })
    const errorSpy = vi.spyOn(ElMessage, 'error').mockImplementation(() => {})
    const wrapper = await mountTaxReport()
    const state = wrapper.vm.$.setupState
    await state.handleTaxCheck()
    await flushPromises()
    expect(errorSpy).toHaveBeenCalledTimes(1)
    expect(errorSpy).toHaveBeenCalledWith('核对参数不正确')
    expect(state.taxCheckError).toContain('期间')
    errorSpy.mockRestore()
    wrapper.unmount()
  })
})
