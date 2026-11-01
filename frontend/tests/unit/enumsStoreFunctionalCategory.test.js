import { describe, it, expect, vi, beforeEach } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'

vi.mock('../../src/api/common', () => {
  const getEnums = vi.fn()
  return { default: { getEnums }, getEnums }
})

import { useEnumsStore } from '../../src/stores/enums'
import commonApi from '../../src/api/common'

// /api/enums 里 expense_functional_categories 的 4 个值（顺序由后端真相源决定）
const FUNCTIONAL_CATEGORIES = ['销售费用', '管理费用', '财务费用', '税金及附加']

beforeEach(() => {
  vi.clearAllMocks()
  setActivePinia(createPinia())
})

describe('费用功能分类下拉选项', () => {
  it('枚举加载后给出 4 个 label=value 的中文选项', async () => {
    commonApi.getEnums.mockResolvedValue({
      values: { expense_functional_categories: FUNCTIONAL_CATEGORIES },
      labels: {}
    })
    const store = useEnumsStore()
    await store.fetchEnums()

    expect(store.expenseFunctionCategoryOptions).toEqual(
      FUNCTIONAL_CATEGORIES.map(v => ({ label: v, value: v }))
    )
  })

  it('枚举未加载时返回空数组而不是报错', () => {
    expect(useEnumsStore().expenseFunctionCategoryOptions).toEqual([])
  })

  it('选项里不会出现营业成本或所得税这类由结转/申报产生的分类', async () => {
    commonApi.getEnums.mockResolvedValue({
      values: { expense_functional_categories: FUNCTIONAL_CATEGORIES },
      labels: {}
    })
    const store = useEnumsStore()
    await store.fetchEnums()

    const values = store.expenseFunctionCategoryOptions.map(o => o.value)
    expect(values).not.toContain('营业成本')
    expect(values).not.toContain('所得税')
  })
})
