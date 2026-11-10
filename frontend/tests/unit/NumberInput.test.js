import { describe, it, expect, afterEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { ElInputNumber } from 'element-plus'
import NumberInput from '../../src/components/NumberInput.vue'

afterEach(() => {
  document.body.innerHTML = ''
})

/**
 * H3 回归：el-input-number 显示与数据脱节。
 *
 * 复现路径（EP 内部 userInput 守卫）：输入框持有焦点、内部 userInput 非空
 * （模拟正在输入尚未 blur）时，外部程序化改 modelValue 会被 EP 忽略——
 * 显示停在旧文本，blur 时还会拿旧文本回写覆盖外部新值。
 * 期望：外部改值后原生 input 显示同步为新值，并经 EP 自身路径补发 update:modelValue。
 */
function mountInput(value, attrs = {}) {
  // attachTo document.body：happy-dom 里 focus()/activeElement 只对已挂载文档生效
  return mount(NumberInput, {
    props: { modelValue: value, ...attrs },
    global: { plugins: [ElInputNumber] },
    attachTo: document.body,
  })
}

async function simulateTyping(wrapper, text) {
  const input = wrapper.find('input').element
  input.focus()
  input.value = text
  input.dispatchEvent(new Event('input', { bubbles: true }))
  // EP el-input 的 handleInput 是 async（内部 await nextTick），事件链需数拍微任务才落到 emit
  await wrapper.vm.$nextTick()
  await wrapper.vm.$nextTick()
  await new Promise(resolve => setTimeout(resolve, 0))
}

describe('NumberInput 外部改值时的显示-数据一致性', () => {
  it('未持焦时外部改值：EP 自身同步显示，不额外派发', async () => {
    const wrapper = mountInput(1)
    const input = wrapper.find('input').element
    await wrapper.setProps({ modelValue: 100 })
    await wrapper.vm.$nextTick()
    expect(input.value).toBe('100')
    // 未持焦时 EP 的 modelValue watch 已同步，不应再由本组件发事件
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
  })

  it('持焦输入中外部改值：显示同步为新值并回发一致事件（H3 主场景）', async () => {
    const wrapper = mountInput(1)
    // 模拟用户键入 "7"（与当前值不同才会进入 EP 输入态）：handleInput → userInput="7"、emit 7
    await simulateTyping(wrapper, '7')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toBe(7)

    // 外部程序化把数量改成 100（如自动带出、自动化填充）
    await wrapper.setProps({ modelValue: 100 })
    await wrapper.vm.$nextTick()

    const input = wrapper.find('input').element
    expect(input.value).toBe('100')
    // EP 经 handleInput 路径重新接住，modelValue 一致
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toBe(100)
    // blur 提交不再回写旧值。真浏览器失焦时原生先发 change 再发 blur，
    // happy-dom 不自动发 change，这里按浏览器序列补发
    input.dispatchEvent(new Event('change', { bubbles: true }))
    input.blur()
    await wrapper.vm.$nextTick()
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toBe(100)
    expect(input.value).toBe('100')
  })

  it('持焦输入中外部改值（带 precision）：显示按 precision 格式化', async () => {
    const wrapper = mountInput(12, { precision: 6 })
    await simulateTyping(wrapper, '12')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toBe(12)

    await wrapper.setProps({ modelValue: 12.3456 })
    await wrapper.vm.$nextTick()

    const input = wrapper.find('input').element
    expect(input.value).toBe('12.345600')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toBe(12.3456)
  })

  it('用户连续输入不被外部回声打断（回声不触发二次派发）', async () => {
    const wrapper = mountInput(1)
    await simulateTyping(wrapper, '10')
    const eventsBefore = wrapper.emitted('update:modelValue')?.length ?? 0
    // 相同值再 setProps（回声）：不应产生新事件
    await wrapper.setProps({ modelValue: 10 })
    await wrapper.vm.$nextTick()
    const eventsAfter = wrapper.emitted('update:modelValue')?.length ?? 0
    expect(eventsAfter).toBe(eventsBefore)
    expect(wrapper.find('input').element.value).toBe('10')
  })
})
