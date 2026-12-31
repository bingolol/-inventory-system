import { setActivePinia } from 'pinia'
import { createLedgerPinia } from '../support/ledger-pinia'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

// P3：伙伴管理的重名确认框必须带「供应商」「客户」标签，不能再写「记录」。

vi.mock('element-plus', () => ({
  ElMessageBox: { confirm: vi.fn() },
  ElMessage: { success: vi.fn(), warning: vi.fn(), error: vi.fn() },
}))

const { captured } = vi.hoisted(() => ({ captured: {} }))

vi.mock('../../src/composables/useAccountAwareData', () => ({
  useAccountAwareData: vi.fn(),
}))

vi.mock('../../src/composables/usePagination', async () => {
  const { ref } = await import('vue')
  return {
    usePagination: () => ({
      page: ref(1), pageSize: ref(20), total: ref(0),
      resetPage: vi.fn(), onCurrentChange: vi.fn(), onSizeChange: vi.fn(),
    }),
  }
})

vi.mock('../../src/composables/useCrudDialog', async () => {
  const { ref } = await import('vue')
  return {
    useCrudDialog: (opts) => {
      captured.api = opts.api
      return {
        dialogVisible: ref(false),
        editingId: ref(null),
        form: ref({}),
        formRef: ref(null),
        submitting: ref(false),
        rules: {},
        openCreate: vi.fn(),
        openEdit: vi.fn(),
        save: vi.fn(),
      }
    },
  }
})

import { ElMessageBox } from 'element-plus'

const DUPLICATE_ERROR = {
  response: { data: { error: { code: 'PARTNER_NAME_SUSPECTED_DUPLICATE', data: { name: '同名客户' } } } },
}

beforeEach(() => {
  setActivePinia(createLedgerPinia())
  vi.clearAllMocks()
  ElMessageBox.confirm.mockResolvedValue()
})

async function confirmTitle(partnerLabel) {
  const createFn = vi.fn()
    .mockRejectedValueOnce(DUPLICATE_ERROR)
    .mockResolvedValueOnce({ id: 1 })
  const PartnerList = (await import('../../src/components/PartnerList.vue')).default
  const wrapper = mount(PartnerList, {
    shallow: true,
    global: { stubs: { 'el-table-column': true, 'el-popconfirm': true } },
    props: {
      title: '伙伴列表',
      partnerLabel,
      api: { getList: vi.fn(), create: createFn, update: vi.fn(), delete: vi.fn() },
    },
  })
  await flushPromises()
  await captured.api.create({ name: '同名客户' })
  const [, title] = ElMessageBox.confirm.mock.calls.at(-1)
  wrapper.unmount()
  return title
}

describe('P3 伙伴管理重名框标签', () => {
  it('供应商页弹框写「供应商重名确认」', async () => {
    await expect(confirmTitle('供应商')).resolves.toBe('供应商重名确认')
  })

  it('客户页弹框写「客户重名确认」', async () => {
    await expect(confirmTitle('客户')).resolves.toBe('客户重名确认')
  })
})
