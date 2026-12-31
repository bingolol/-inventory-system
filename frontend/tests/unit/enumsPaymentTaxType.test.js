import { createLedgerScope } from '../../src/utils/ledgerScope'
import { createLedgerPinia } from '../support/ledger-pinia'
/**
 * #374 缴款税种选项：值集与标签唯一出处 /api/enums 的 payment_tax_type 域
 *
 * 锁三件事：
 * 1. 选项键集与后端 enums.PaymentTaxType 一致（契约测试读后端真值，不是手抄一份）；
 * 2. 知识域 knowledge_tax_type 与缴款域不合并（cit 与 income_tax 各在自己的域里）；
 * 3. 域缺失/域值集为空/键集漂移都显式失败，不返回空数组冒充「没有选项」。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { readFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { setActivePinia, createPinia } from 'pinia'

vi.mock('../../src/api/common', () => {
  const getEnums = vi.fn()
  return { default: { getEnums }, getEnums }
})

import { useEnumsStore } from '../../src/stores/enums'
import { useAccountStore } from '../../src/stores/account'
import commonApi from '../../src/api/common'
import { decodeEnumDomain, DecodeError } from '../../src/composables/readResource'

// 后端真相源：直接读 backend/enums.py，避免手抄第二份值集（抄本漂移时用例会红）
const HERE = path.dirname(fileURLToPath(import.meta.url))
const ENUMS_PY = readFileSync(path.resolve(HERE, '../../../backend/enums.py'), 'utf-8')

function backendValues(className) {
  const block = ENUMS_PY.split(`class ${className}:`)[1]
  if (!block) throw new Error(`backend/enums.py 里没有 ${className}`)
  const body = block.split(/\nclass /)[0]
  return [...body.matchAll(/^\s{4}[A-Z_]+\s*=\s*"([^"]+)"/gm)].map(match => match[1])
}

const PAYMENT_VALUES = backendValues('PaymentTaxType')
const KNOWLEDGE_VALUES = backendValues('KnowledgeTaxType')

const ENVELOPE = {
  values: {
    payment_tax_type: PAYMENT_VALUES,
    knowledge_tax_type: KNOWLEDGE_VALUES,
  },
  labels: {
    payment_tax_type: { vat: '增值税', surcharge: '附加税', income_tax: '企业所得税', iit: '个人所得税' },
    knowledge_tax_type: { vat: '增值税', surcharge: '附加税', cit: '企业所得税', iit: '个人所得税' },
  },
}

beforeEach(() => {
  vi.clearAllMocks()
  setActivePinia(createPinia())
})

describe('缴款税种下拉（#374）', () => {
  it('选项键集与后端 PaymentTaxType 逐项一致', async () => {
    commonApi.getEnums.mockResolvedValue(ENVELOPE)
    const store = useEnumsStore()
    await store.fetchEnums()

    expect(store.paymentTaxTypeOptions.map(option => option.value)).toEqual(PAYMENT_VALUES)
    expect(store.paymentTaxTypeOptions).toContainEqual({ value: 'income_tax', label: '企业所得税' })
  })

  it('知识域与缴款域不合并：cit 只在知识域，income_tax 只在缴款域', async () => {
    commonApi.getEnums.mockResolvedValue(ENVELOPE)
    const store = useEnumsStore()
    await store.fetchEnums()

    const payment = store.paymentTaxTypeOptions.map(option => option.value)
    const knowledge = store.getValues('knowledge_tax_type')
    expect(payment).toContain('income_tax')
    expect(payment).not.toContain('cit')
    expect(knowledge).toContain('cit')
    expect(knowledge).not.toContain('income_tax')
    // 两个域各有自己的标签：同一个中文「企业所得税」对不同的后端取值
    expect(store.getLabel('payment_tax_type', 'income_tax')).toBe('企业所得税')
    expect(store.getLabel('knowledge_tax_type', 'cit')).toBe('企业所得税')
  })

  it('域缺失时 domainOptions 报错，不返回空数组冒充「没有选项」', async () => {
    commonApi.getEnums.mockResolvedValue({ values: { payment_tax_type: PAYMENT_VALUES }, labels: {} })
    const store = useEnumsStore()
    await store.fetchEnums()

    expect(() => store.domainOptions('declaration_tax_type')).toThrow(DecodeError)
    // 已下发的域仍可用
    expect(store.domainOptions('payment_tax_type').map(option => option.value)).toEqual(PAYMENT_VALUES)
  })

  it('域值集为空同样报错（空不是「没有可选项」，是契约没给）', () => {
    expect(() => decodeEnumDomain(
      { values: { payment_tax_type: [] }, labels: {} }, 'payment_tax_type'
    )).toThrow(/值集为空/)
  })

  it.each([
    ['缺失', { values: { knowledge_tax_type: KNOWLEDGE_VALUES }, labels: {} }],
    ['空集', { values: { payment_tax_type: [] }, labels: {} }],
  ])('成功信封但缴款域%s时，页面选项 getter 必须显式报错', async (_case, payload) => {
    commonApi.getEnums.mockResolvedValue(payload)
    const store = useEnumsStore()
    await store.fetchEnums()

    expect(store.status).toBe('success')
    expect(() => store.paymentTaxTypeOptions).toThrow(DecodeError)
  })

  it('旧账本迟到失败不得清掉新账本已成功的枚举', async () => {
    let rejectOld
    const oldRequest = new Promise((_, reject) => { rejectOld = reject })
    commonApi.getEnums
      .mockReturnValueOnce(oldRequest)
      .mockResolvedValueOnce(ENVELOPE)
    setActivePinia(createLedgerPinia())
    const accountStore = useAccountStore()
    accountStore.setCurrentAccount('1')
    const store = useEnumsStore()

    const oldFetch = store.fetchEnums()
    accountStore.setCurrentAccount('2')
    await store.fetchEnums()
    expect(store.status).toBe('success')

    rejectOld(new Error('old account failed'))
    await oldFetch

    expect(store.status).toBe('success')
    expect(store.enums).not.toBeNull()
    expect(accountStore.currentAccountId).toBe('2')
    expect(store.loadedAccountId).toBe(createLedgerScope().key())
  })

  it('键集漂移（标签落在值集之外）让整包枚举落 error，不静默丢标签', async () => {
    commonApi.getEnums.mockResolvedValue({
      values: { payment_tax_type: PAYMENT_VALUES },
      labels: { payment_tax_type: { vat: '增值税', income_tax: '企业所得税', cit: '企业所得税' } },
    })
    const store = useEnumsStore()
    await store.fetchEnums()

    expect(store.status).toBe('error')
    expect(store.enums).toBeNull()
    expect(store.paymentTaxTypeOptions).toEqual([])
  })

  it('枚举请求本身失败时落 error，选项为空但不冒充成功', async () => {
    commonApi.getEnums.mockRejectedValue(new Error('500 Internal Server Error'))
    const store = useEnumsStore()
    await store.fetchEnums()

    expect(store.status).toBe('error')
    expect(store.loaded).toBe(false)
    expect(store.paymentTaxTypeOptions).toEqual([])
    expect(store.errorMessage).toBeTruthy()
  })
})
