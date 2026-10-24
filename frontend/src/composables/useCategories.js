import { ref } from 'vue'
import productsApi from '../api/products'

/**
 * 商品分类加载（统一入口）
 *
 * 替代 Products / Inventory / InventorySection 三处逐字相同的加载函数。
 * 分类下拉加载失败降级为空列表（不阻断主流程，沿用原 console.error 行为）。
 */
export function useCategories() {
  const categories = ref([])

  async function loadCategories() {
    try {
      categories.value = await productsApi.getCategories()
    } catch (e) {
      categories.value = []
      console.error('[useCategories] 加载分类失败', e)
    }
  }

  return { categories, loadCategories }
}
