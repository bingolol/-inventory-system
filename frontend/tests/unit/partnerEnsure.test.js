import { testBinding } from '../support/ledger-pinia'
import { setActivePinia } from 'pinia'
import { createLedgerPinia } from '../support/ledger-pinia'
import { describe, it, expect, vi, beforeEach } from 'vitest'

// P2：销售页快捷新建客户必须先重名确认，预载列表命中则直接复用。

vi.mock('element-plus', () => ({
  ElMessageBox: { confirm: vi.fn() },
}))

import { ElMessageBox } from 'element-plus'
import { ensureCustomerId } from '../../src/utils/partnerEnsure'
import { PartnerCreateCancelled } from '../../src/utils/partnerConfirm'

const DUPLICATE_ERROR = {
  response: { data: { error: { code: 'PARTNER_NAME_SUSPECTED_DUPLICATE', data: { name: '同名客户' } } } },
}

beforeEach(() => {
  setActivePinia(createLedgerPinia())
  vi.clearAllMocks()
  ElMessageBox.confirm.mockResolvedValue()
})

describe('P2 销售页快捷新建客户', () => {
  it('预载列表命中同名客户：直接复用，不发创建请求', async () => {
    const partners = [{ id: 3, name: '甲客户' }]
    const createFn = vi.fn()

    await expect(ensureCustomerId({ name: ' 甲客户 ', partners, createFn })).resolves.toBe(3)
    expect(createFn).not.toHaveBeenCalled()
  })

  it('预载未命中：提交时建一次，首次带 confirm_duplicate_name=false', async () => {
    const partners = []
    const createFn = vi.fn().mockResolvedValue({ entity_id: 9, data: { name: '乙客户' } })

    await expect(ensureCustomerId({ name: '乙客户', partners, createFn })).resolves.toBe(9)
    expect(createFn).toHaveBeenCalledTimes(1)
    expect(createFn).toHaveBeenCalledWith({ name: '乙客户', confirm_duplicate_name: false }, testBinding)
    expect(partners).toContainEqual({ id: 9, name: '乙客户' })
  })

  it('后端判重名时弹确认，确认后带 true 二次提交', async () => {
    const partners = []
    const createFn = vi.fn()
      .mockRejectedValueOnce(DUPLICATE_ERROR)
      .mockResolvedValueOnce({ entity_id: 10, data: { name: '同名客户' } })

    await expect(ensureCustomerId({ name: '同名客户', partners, createFn })).resolves.toBe(10)
    expect(ElMessageBox.confirm).toHaveBeenCalledTimes(1)
    const [text, title] = ElMessageBox.confirm.mock.calls[0]
    expect(title).toBe('客户重名确认')
    expect(text).toContain('同名客户')
    expect(createFn).toHaveBeenLastCalledWith({ name: '同名客户', confirm_duplicate_name: true }, testBinding)
  })

  it('用户取消重名确认：抛取消标记，不二次提交', async () => {
    ElMessageBox.confirm.mockRejectedValueOnce('cancel')
    const createFn = vi.fn().mockRejectedValueOnce(DUPLICATE_ERROR)

    await expect(ensureCustomerId({ name: '同名客户', partners: [], createFn }))
      .rejects.toBeInstanceOf(PartnerCreateCancelled)
    expect(createFn).toHaveBeenCalledTimes(1)
  })
})
