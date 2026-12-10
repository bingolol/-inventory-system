import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'

// D1 回归：首次建账表单必须补齐 taxpayer_type / urban_tax_rate_tier 两个必答控件，
// 选项与中文标签从 /api/enums 消费（后端 InitialSetupRequest 不设默认值）。

vi.mock('vue-router', () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}))

vi.mock('../../src/api/index', () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
  },
}))

vi.mock('../../src/api/common', () => ({
  default: { getEnums: vi.fn() },
  getEnums: vi.fn(),
}))

import api from '../../src/api/index'
import commonApi, { getEnums } from '../../src/api/common'

const ENUMS_PAYLOAD = {
  values: {
    // 建账身份只给两个：small_micro 是所得税优惠资格，不是建账身份（#403）
    account_setup_taxpayer_type: ['small_scale', 'general'],
    taxpayer_type: ['small_scale', 'general', 'small_micro'],
    urban_tax_rate_tier: ['city', 'county', 'other'],
  },
  labels: {
    taxpayer_type: { small_scale: '小规模纳税人', general: '一般纳税人', small_micro: '小型微利企业' },
    urban_tax_rate_tier: { city: '市区（7%）', county: '县城、镇（5%）', other: '其他地区（1%）' },
  },
}

async function mountLoginAsFirstTime() {
  // 枚举 store 走 default 导出调用，两个实例都要 mock 到同一载荷
  commonApi.getEnums.mockResolvedValue(ENUMS_PAYLOAD)
  getEnums.mockResolvedValue(ENUMS_PAYLOAD)
  api.get.mockResolvedValue({ hasUsers: false, can_bootstrap: true })
  api.post.mockResolvedValue({
    access_token: 'tok', refresh_token: 'ref', username: 'bigboss',
    account_id: 1, role: 'admin', expires_in: 7200,
  })
  const Login = (await import('../../src/views/Login.vue')).default
  const wrapper = mount(Login, {
    global: {
      stubs: {
        'el-card': { template: '<div><slot /></div>' },
        'el-form': {
          template: '<form @submit.prevent="$emit(\'submit\', $event)"><slot /></form>',
          methods: { validate: () => Promise.resolve(true) },
        },
        'el-form-item': { template: '<div :data-prop="prop"><slot /></div>', props: ['prop'] },
        'el-input': {
          props: ['modelValue'],
          template: '<input :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" />',
        },
        'el-select': {
          props: ['modelValue'],
          template: '<select :data-placeholder="placeholder" @change="$emit(\'update:modelValue\', $event.target.value)"><slot /></select>',
          props_placeholder: true,
        },
        'el-option': {
          props: ['label', 'value'],
          template: '<option :value="value">{{ label }}</option>',
        },
        'el-button': { template: '<button @click="$emit(\'click\')"><slot /></button>', props: ['loading', 'type'] },
        'el-checkbox': true,
        'el-alert': true,
        'el-icon': true,
        Loading: true,
        CircleCheckFilled: true,
      },
    },
  })
  await flushPromises()
  return wrapper
}

beforeEach(() => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
  localStorage.clear()
})

describe('首次建账表单（D1）', () => {
  // mountLoginAsFirstTime 里有动态 import('../../src/views/Login.vue')，
  // 并行跑全套件时首次编译较慢（单跑约 1.6s，并行时可能超 5s 默认阈值），
  // 故本条单独放宽到 15s。
  it('渲染纳税人身份与城建税档次两个必选下拉，选项与标签取自 /api/enums', async () => {
    const wrapper = await mountLoginAsFirstTime()

    const propBlocks = wrapper.findAll('[data-prop]')
    const propsList = propBlocks.map(node => node.attributes('data-prop'))
    expect(propsList).toContain('taxpayer_type')
    expect(propsList).toContain('urban_tax_rate_tier')

    const text = wrapper.text()
    expect(text).toContain('小规模纳税人')
    expect(text).toContain('一般纳税人')
    // 小型微利是所得税优惠资格，不是建账身份：注册页不给这个选项
    expect(text).not.toContain('小型微利企业')
    expect(text).toContain('市区（7%）')
    expect(text).toContain('其他地区（1%）')
    // 初始化按钮仍在
    expect(text).toContain('初始化系统')
  }, 15000)

  it('首启界面不给「已经初始化过？直接登录」这类退路', async () => {
    const wrapper = await mountLoginAsFirstTime()

    // 建号是空库唯一入口：给一条回登录框的链接，等于允许跳过初始化。
    expect(wrapper.text()).not.toContain('已经初始化过')
    expect(wrapper.text()).not.toContain('直接登录')
  }, 15000)

  it('取不到引导状态时按登录页处理，不显示建号表单', async () => {
    getEnums.mockResolvedValue(ENUMS_PAYLOAD)
    api.get.mockRejectedValue(new Error('network down'))
    const Login = (await import('../../src/views/Login.vue')).default
    const wrapper = mount(Login, {
      global: {
        stubs: {
          'el-card': { template: '<div><slot /></div>' },
          'el-form': { template: '<form><slot /></form>' },
          'el-form-item': { template: '<div :data-prop="prop"><slot /></div>', props: ['prop'] },
          'el-input': { template: '<input />', props: ['modelValue'] },
          'el-select': { template: '<select><slot /></select>', props: ['modelValue'] },
          'el-button': { template: '<button><slot /></button>' },
          'el-checkbox': true,
          'el-icon': true,
        },
      },
    })
    await flushPromises()

    const propsList = wrapper.findAll('[data-prop]').map(node => node.attributes('data-prop'))
    expect(propsList).not.toContain('taxpayer_type')
    expect(wrapper.text()).toContain('登 录')
  }, 15000)

  it('提交注册时携带两个字段的取值', async () => {
    const wrapper = await mountLoginAsFirstTime()

    const inputs = wrapper.findAll('input')
    // 表单输入顺序：用户名、密码、确认密码
    await inputs[0].setValue('bigboss')
    await inputs[1].setValue('secret-123')
    await inputs[2].setValue('secret-123')

    const selects = wrapper.findAll('select')
    await selects[0].setValue('small_scale')
    await selects[1].setValue('city')

    // el-button native-type="submit" 在 happy-dom 不触发原生提交，直接发 form submit
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    expect(api.post).toHaveBeenCalledWith('/auth/register', {
      username: 'bigboss',
      password: 'secret-123',
      taxpayer_type: 'small_scale',
      urban_tax_rate_tier: 'city',
    })
  })

  it('登录形态（非首次）不渲染这两个下拉', async () => {
    getEnums.mockResolvedValue(ENUMS_PAYLOAD)
    api.get.mockResolvedValue({ hasUsers: true, can_bootstrap: false })
    const Login = (await import('../../src/views/Login.vue')).default
    const wrapper = mount(Login, {
      global: {
        stubs: {
          'el-card': { template: '<div><slot /></div>' },
          'el-form': { template: '<form><slot /></form>' },
          'el-form-item': { template: '<div :data-prop="prop"><slot /></div>', props: ['prop'] },
          'el-input': { template: '<input />', props: ['modelValue'] },
          'el-select': { template: '<select><slot /></select>', props: ['modelValue'] },
          'el-button': { template: '<button><slot /></button>' },
          'el-checkbox': true,
          'el-icon': true,
        },
      },
    })
    await flushPromises()

    const propsList = wrapper.findAll('[data-prop]').map(node => node.attributes('data-prop'))
    expect(propsList).not.toContain('taxpayer_type')
    expect(propsList).not.toContain('urban_tax_rate_tier')
    expect(wrapper.text()).toContain('登 录')
  })
})
