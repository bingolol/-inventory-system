/**
 * #368 前端取数资源深模块的 Interface 契约
 *
 * 锁的是模块自己的不变量，不是某个页面的实现细节：
 * 成功/真空/拒绝/缺键/错类型/重试/迟到响应/枚举域 八类。
 * 每个用例都通过公开出口（status/data/error/empty/reload）断言，
 * 换 Adapter（HTTP / Fake）时这些用例不需要改——这正是「同一个 Interface」的含义。
 */
import { describe, it, expect, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import {
  createReadResource, decodeNumbers, decodePage, decodeList, decodeFields,
  decodeEnumsEnvelope, decodeEnumDomain, DecodeError,
  RESOURCE_LOADING, RESOURCE_ERROR, RESOURCE_SUCCESS, readStateText,
} from '../../src/composables/readResource'
import { createFakeReadResource, httpReadResource } from '../../src/composables/readAdapters'

describe('ReadResource：成功与真实空', () => {
  it('成功时发布解码后的数据，status=success、empty=false', async () => {
    const resource = createFakeReadResource({
      script: [{ items: [{ id: 1 }], total: 1 }],
      decode: (raw) => decodePage(raw, { label: '流水' }),
    })
    expect(resource.status.value).toBe(RESOURCE_LOADING)
    await resource.reload()
    expect(resource.status.value).toBe(RESOURCE_SUCCESS)
    expect(resource.data.value.items).toHaveLength(1)
    expect(resource.error.value).toBeNull()
    expect(resource.empty.value).toBe(false)
  })

  it('成功且合法空数据才落 empty（items=[] 是真空，不是失败）', async () => {
    const resource = createFakeReadResource({
      script: [{ items: [], total: 0 }],
      decode: (raw) => decodePage(raw, { label: '流水' }),
      isEmpty: (data) => data.items.length === 0,
    })
    await resource.reload()
    expect(resource.status.value).toBe(RESOURCE_SUCCESS)
    expect(resource.empty.value).toBe(true)
  })

  it('HTTP Adapter 与 Fake Adapter 走同一 Interface', async () => {
    const request = vi.fn().mockResolvedValue({ items: [{ id: 7 }], total: 1 })
    const resource = httpReadResource({
      request,
      decode: (raw) => decodePage(raw, { label: '流水' }),
    })
    await resource.reload()
    expect(request).toHaveBeenCalledTimes(1)
    expect(resource.status.value).toBe(RESOURCE_SUCCESS)
    expect(resource.data.value.items[0].id).toBe(7)
  })
})

describe('ReadResource：失败不等于空', () => {
  it('请求拒绝时落 error、data 清空、empty=false', async () => {
    const resource = createFakeReadResource({
      script: [new Error('500 Internal Server Error')],
      decode: (raw) => decodePage(raw, { label: '流水' }),
      isEmpty: (data) => data.items.length === 0,
    })
    await resource.reload()
    expect(resource.status.value).toBe(RESOURCE_ERROR)
    expect(resource.data.value).toBeNull()
    expect(resource.empty.value).toBe(false)
    expect(resource.error.value.message).toBeTruthy()
  })

  it('缺必填键落 error，不转成成功空列表', async () => {
    const resource = createFakeReadResource({
      script: [{ total: 3 }],
      decode: (raw) => decodePage(raw, { label: '流水' }),
      isEmpty: (data) => data.items.length === 0,
    })
    await resource.reload()
    expect(resource.status.value).toBe(RESOURCE_ERROR)
    expect(resource.data.value).toBeNull()
    expect(resource.empty.value).toBe(false)
    expect(resource.error.value.message).toContain('items')
  })

  it('items 非数组落 error，不拿 length 冒充计数', async () => {
    const resource = createFakeReadResource({
      script: [{ items: { 0: { id: 1 } }, total: 1 }],
      decode: (raw) => decodePage(raw, { label: '流水' }),
    })
    await resource.reload()
    expect(resource.status.value).toBe(RESOURCE_ERROR)
    expect(resource.error.value.message).toContain('不是数组')
  })

  it.each([
    ['缺失', { items: [] }],
    ['null', { items: [], total: null }],
    ['非数字', { items: [], total: 'many' }],
  ])('total %s 时落 error，不发布成功空页', async (_case, payload) => {
    const resource = createFakeReadResource({
      script: [payload],
      decode: (raw) => decodePage(raw, { label: '流水' }),
      isEmpty: (data) => data.items.length === 0,
    })
    await resource.reload()
    expect(resource.status.value).toBe(RESOURCE_ERROR)
    expect(resource.data.value).toBeNull()
    expect(resource.empty.value).toBe(false)
    expect(resource.error.value.message).toContain('total')
  })

  it('字段类型错误落 error（金额是对象/字符串乱码都算）', async () => {
    const bad = createFakeReadResource({
      script: [{ amount: { value: 1 } }],
      decode: (raw) => decodeNumbers(raw, ['amount'], { label: '金额' }),
    })
    await bad.reload()
    expect(bad.status.value).toBe(RESOURCE_ERROR)

    const garbage = createFakeReadResource({
      script: [{ amount: 'not-a-number' }],
      decode: (raw) => decodeNumbers(raw, ['amount'], { label: '金额' }),
    })
    await garbage.reload()
    expect(garbage.status.value).toBe(RESOURCE_ERROR)
  })
})

describe('ReadResource：null ≠ 0', () => {
  it('null 是缺证，原样保留；0 是真实值，原样保留', async () => {
    const resource = createFakeReadResource({
      script: [{ missing: null, zero: 0 }],
      decode: (raw) => decodeNumbers(raw, ['missing', 'zero'], { label: '金额' }),
    })
    await resource.reload()
    expect(resource.data.value.missing).toBeNull()
    expect(resource.data.value.zero).toBe(0)
  })

  it('缺键与空串都不折成 0，各自报错', async () => {
    for (const payload of [{}, { amount: '' }]) {
      const resource = createFakeReadResource({
        script: [payload],
        decode: (raw) => decodeNumbers(raw, ['amount'], { label: '金额' }),
      })
      await resource.reload()
      expect(resource.status.value).toBe(RESOURCE_ERROR)
      expect(resource.data.value).toBeNull()
    }
  })
})

describe('ReadResource：重试与迟到响应', () => {
  it('失败后重试成功，错误态清除且数据恢复', async () => {
    const resource = createFakeReadResource({
      script: [new Error('500'), { items: [{ id: 2 }], total: 1 }],
      decode: (raw) => decodePage(raw, { label: '流水' }),
    })
    await resource.reload()
    expect(resource.status.value).toBe(RESOURCE_ERROR)
    await resource.reload()
    expect(resource.status.value).toBe(RESOURCE_SUCCESS)
    expect(resource.error.value).toBeNull()
    expect(resource.data.value.items[0].id).toBe(2)
  })

  it('请求键变化后，旧请求的迟到返回不得覆盖新状态（账本 latest-wins）', async () => {
    let accountId = 'A'
    let releaseOld
    const oldPending = new Promise(resolve => { releaseOld = resolve })
    const script = [{ pending: oldPending }, { items: [{ id: 'B' }], total: 1 }]
    const resource = createFakeReadResource({
      script,
      key: () => accountId,
      decode: (raw) => decodePage(raw, { label: '流水' }),
    })

    const first = resource.reload()          // 账本 A 的请求挂起
    accountId = 'B'                           // 切账本
    const second = resource.reload()          // 账本 B 立即返回
    await second
    expect(resource.data.value.items[0].id).toBe('B')

    releaseOld({ items: [{ id: 'A' }], total: 1 })  // A 迟到
    await first
    expect(resource.status.value).toBe(RESOURCE_SUCCESS)
    expect(resource.data.value.items[0].id).toBe('B')
  })

  it('新一代请求失败时，旧一代成功数据也不得残留冒充当前结果', async () => {
    const script = [{ items: [{ id: 1 }], total: 1 }, new Error('500')]
    const resource = createFakeReadResource({
      script,
      decode: (raw) => decodePage(raw, { label: '流水' }),
    })
    await resource.reload()
    expect(resource.data.value.items[0].id).toBe(1)
    await resource.reload()
    expect(resource.status.value).toBe(RESOURCE_ERROR)
    expect(resource.data.value).toBeNull()
  })
})

describe('枚举契约：域缺失 / 加载失败 / 键集漂移', () => {
  const ENVELOPE = {
    values: {
      payment_tax_type: ['vat', 'surcharge', 'income_tax', 'iit'],
      knowledge_tax_type: ['vat', 'surcharge', 'cit', 'iit'],
    },
    labels: {
      payment_tax_type: { vat: '增值税', surcharge: '附加税', income_tax: '企业所得税', iit: '个人所得税' },
    },
  }

  it('域存在时给出选项，标签缺失回落原值', () => {
    const enums = decodeEnumsEnvelope(ENVELOPE)
    const domain = decodeEnumDomain(enums, 'payment_tax_type')
    expect(domain.values).toEqual(['vat', 'surcharge', 'income_tax', 'iit'])
    expect(domain.options[2]).toEqual({ value: 'income_tax', label: '企业所得税' })
    const knowledge = decodeEnumDomain(enums, 'knowledge_tax_type')
    expect(knowledge.options.map(o => o.label)).toEqual(['vat', 'surcharge', 'cit', 'iit'])
  })

  it('域缺失报错，不返回空数组冒充「没有选项」', () => {
    const enums = decodeEnumsEnvelope(ENVELOPE)
    expect(() => decodeEnumDomain(enums, 'declaration_tax_type')).toThrow(DecodeError)
  })

  it('域加载失败（枚举请求本身失败）时资源落 error', async () => {
    const resource = createFakeReadResource({
      script: [new Error('500')],
      decode: decodeEnumsEnvelope,
      label: '系统选项',
    })
    await resource.reload()
    expect(resource.status.value).toBe(RESOURCE_ERROR)
    expect(resource.empty.value).toBe(false)
  })

  it('标签键集漂移（标签落在值集之外）整包报错，不静默丢标签', () => {
    const drifted = {
      values: { payment_tax_type: ['vat', 'surcharge'] },
      labels: { payment_tax_type: { vat: '增值税', income_tax: '企业所得税' } },
    }
    expect(() => decodeEnumsEnvelope(drifted)).toThrow(/键集漂移/)
  })

  it('缴款域与知识域不合并：income_tax 与 cit 各在自己的域里', () => {
    const enums = decodeEnumsEnvelope(ENVELOPE)
    expect(decodeEnumDomain(enums, 'payment_tax_type').values).toContain('income_tax')
    expect(decodeEnumDomain(enums, 'payment_tax_type').values).not.toContain('cit')
    expect(decodeEnumDomain(enums, 'knowledge_tax_type').values).toContain('cit')
  })
})

describe('解码器：形状判据', () => {
  it('decodeList 只接受数组', () => {
    expect(decodeList([1, 2])).toEqual([1, 2])
    expect(() => decodeList({ items: [] })).toThrow(DecodeError)
  })

  it('decodeFields 校验类型，不把字符串当数字', () => {
    expect(decodeFields({ name: 'a' }, { name: 'string' }).name).toBe('a')
    expect(() => decodeFields({ name: 1 }, { name: 'string' })).toThrow(/类型错误/)
  })

  it('空态文案：loading / error 都不得说成「暂无数据」', () => {
    expect(readStateText(RESOURCE_LOADING, false, '暂无数据')).toBe('取数中…')
    expect(readStateText(RESOURCE_ERROR, false, '暂无数据')).toBe('取数失败')
    expect(readStateText(RESOURCE_SUCCESS, true, '暂无数据')).toBe('暂无数据')
    expect(readStateText(RESOURCE_SUCCESS, false, '暂无数据')).toBe('')
  })

  it('未知异常也归一成结构化错误（不抛给调用方）', async () => {
    const resource = createReadResource({
      load: () => Promise.reject('plain string failure'),
      decode: (raw) => raw,
    })
    await flushPromises()
    await resource.reload()
    expect(resource.status.value).toBe(RESOURCE_ERROR)
    expect(typeof resource.error.value.message).toBe('string')
  })
})
