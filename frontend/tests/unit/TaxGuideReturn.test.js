import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'
import TaxGuideReturn from '../../src/components/TaxGuideReturn.vue'

async function render(path) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
  })
  await router.push(path)
  await router.isReady()
  return mount(TaxGuideReturn, {
    global: { plugins: [router], stubs: { RouterLink: { template: '<a><slot /></a>' } } },
  })
}

describe('办税引导返回横幅', () => {
  it('切到附加税申报后不显示上一事项的引导横幅', async () => {
    const wrapper = await render('/period-end-tax?tab=surcharge&guidePeriod=2026-09&guideTopic=salary')

    expect(wrapper.find('.tax-guide-return').exists()).toBe(false)
    wrapper.unmount()
  })

  it('税务报表标签保留引导上下文', async () => {
    const wrapper = await render('/period-end-tax?tab=tax&guidePeriod=2026-09&guideTopic=salary')

    expect(wrapper.text()).toContain('工资个税申报')
    wrapper.unmount()
  })

  it('没有 tab 参数时按默认税务报表处理', async () => {
    const wrapper = await render('/period-end-tax?guidePeriod=2026-09&guideTopic=vat')

    expect(wrapper.text()).toContain('增值税及附加税申报')
    wrapper.unmount()
  })
})
