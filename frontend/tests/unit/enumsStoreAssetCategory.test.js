import { describe, it, expect, vi, beforeEach } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'

vi.mock('../../src/api/common', () => {
  const getEnums = vi.fn()
  return { default: { getEnums }, getEnums }
})

import { useEnumsStore } from '../../src/stores/enums'
import commonApi from '../../src/api/common'

// #191：两类资产各自独立清单，值由后端 enums.py 经 /api/enums 下发，界面不抄第二份
const ASSET_CATEGORIES = ['房屋及建筑物', '机器设备', '电子设备', '其他']
const INTANGIBLE_CATEGORIES = ['土地使用权', '专利权', '软件', '其他']

const ENUM_PAYLOAD = {
  values: {
    asset_categories: ASSET_CATEGORIES,
    intangible_asset_categories: INTANGIBLE_CATEGORIES
  },
  labels: {}
}

beforeEach(() => {
  vi.clearAllMocks()
  setActivePinia(createPinia())
})

describe('资产类别下拉选项', () => {
  it('固定资产与无形资产各取自己的清单，label=value', async () => {
    commonApi.getEnums.mockResolvedValue(ENUM_PAYLOAD)
    const store = useEnumsStore()
    await store.fetchEnums()

    expect(store.assetCategoryOptions).toEqual(ASSET_CATEGORIES.map(v => ({ label: v, value: v })))
    expect(store.intangibleAssetCategoryOptions).toEqual(
      INTANGIBLE_CATEGORIES.map(v => ({ label: v, value: v }))
    )
  })

  it('两类清单不合并：固定资产下拉里不会出现无形资产专有类别', async () => {
    commonApi.getEnums.mockResolvedValue(ENUM_PAYLOAD)
    const store = useEnumsStore()
    await store.fetchEnums()

    const values = store.assetCategoryOptions.map(o => o.value)
    expect(values).not.toContain('土地使用权')
    expect(values).not.toContain('软件')
  })

  it('枚举未加载时返回空数组而不是报错', () => {
    expect(useEnumsStore().assetCategoryOptions).toEqual([])
    expect(useEnumsStore().intangibleAssetCategoryOptions).toEqual([])
  })
})
