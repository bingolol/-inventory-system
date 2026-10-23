import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import TaxGuide from '../../src/views/TaxGuide.vue'
import { useAccountStore } from '../../src/stores/account'
import { loadTaxGuideContext } from '../../src/utils/taxGuideContext'
vi.mock('../../src/utils/taxGuideContext', async importOriginal => ({
  ...await importOriginal(), loadTaxGuideContext: vi.fn()
}))
beforeEach(() => loadTaxGuideContext.mockReset().mockResolvedValue({ scope: '模拟账本数据', metrics: [], next: '请核对平台', note: '读取已有记录', records: [] }))

describe('办税引导', () => {
  it('经营者可以从进项确认切换到工资个税，并查看来源与核对要求', async () => {
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }] })
    await router.push('/period-end-tax?tab=guide')
    const wrapper = mount(TaxGuide, { global: { plugins: [createPinia(), router] } })
    expect(wrapper.text()).toContain('进项用途确认')
    expect(wrapper.text()).toContain('四川当前菜单待核实')
    expect(wrapper.text()).toContain('不会代替税务平台提交申报')
    await wrapper.get('button[data-topic="salary"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('h2').text()).toContain('工资个税申报')
    expect(wrapper.text()).toContain('自然人电子税务局')
    expect(wrapper.text()).toContain('申报成功不等于缴款成功')
    const sources = wrapper.findAll('a[target="_blank"]')
    expect(sources.length).toBeGreaterThan(0)
    for (const source of sources) {
      expect(new URL(source.attributes('href')).hostname).toMatch(/(^|\.)chinatax\.gov\.cn$/)
      expect(source.attributes('rel')).toContain('noopener')
    }
    wrapper.unmount()
  })

  it('四项引导均能显示操作与官方来源，系统检查入口可导航', async () => {
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }] })
    await router.push('/period-end-tax?tab=guide')
    const wrapper = mount(TaxGuide, { global: { plugins: [createPinia(), router] } })
    for (const topic of ['input', 'vat', 'income', 'salary']) {
      await wrapper.get(`button[data-topic="${topic}"]`).trigger('click')
      await flushPromises()
      expect(wrapper.findAll('.operation-steps li')).toHaveLength(4)
      expect(wrapper.text()).toContain('公开资料查阅：2026-10-23')
      expect(wrapper.text()).toContain('四川当前菜单待核实')
      expect(wrapper.findAll('.source-row a').length).toBeGreaterThan(0)
    }
    await wrapper.get('button[data-topic="vat"]').trigger('click')
    await flushPromises()
    await wrapper.findAll('a').find(a => a.text().includes('打开税务报表')).trigger('click')
    await router.isReady()
    await new Promise(resolve => setTimeout(resolve, 0))
    expect(router.currentRoute.value.query.tab).toBe('tax')
    wrapper.unmount()
  })

  it('切换到小规模账本时提示适用范围，切回一般纳税人后移除提示', async () => {
    const pinia = createPinia()
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }] })
    const wrapper = mount(TaxGuide, { global: { plugins: [pinia, router] } })
    const store = useAccountStore(pinia)
    store.setAccounts([{ id: 1, taxpayer_type: 'small_scale' }, { id: 2, taxpayer_type: 'general' }])
    store.setCurrentAccount(1)
    await wrapper.vm.$nextTick()
    expect(wrapper.text()).toContain('当前账本不是已确认的一般纳税人')
    store.setCurrentAccount(2)
    await wrapper.vm.$nextTick()
    expect(wrapper.text()).not.toContain('当前账本不是已确认的一般纳税人')
    wrapper.unmount()
  })

  it('切换账本后忽略旧账本迟到结果，读取失败不显示旧金额', async () => {
    let finishOld
    loadTaxGuideContext.mockImplementationOnce(() => new Promise(resolve => { finishOld = resolve }))
    const pinia = createPinia()
    const store = useAccountStore(pinia)
    store.setAccounts([{ id: 1, name: '旧账本', taxpayer_type: 'general' }, { id: 2, name: '新账本', taxpayer_type: 'general' }])
    store.setCurrentAccount(1)
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }] })
    await router.push('/period-end-tax?tab=guide&guidePeriod=2026-09')
    const wrapper = mount(TaxGuide, { global: { plugins: [pinia, router] } })
    store.setCurrentAccount(2)
    await flushPromises()
    finishOld({ scope: '旧账本金额不得显示', metrics: [], next: '', note: '', records: [] })
    await flushPromises()
    expect(wrapper.text()).toContain('新账本')
    expect(wrapper.text()).not.toContain('旧账本金额不得显示')
    loadTaxGuideContext.mockRejectedValueOnce(new Error('失败'))
    await wrapper.findAll('button').find(b => b.text().includes('重新读取账本数据')).trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('账本数据读取失败')
    expect(wrapper.text()).not.toContain('模拟账本数据')
    wrapper.unmount()
  })
})
