import { decodePage } from './readResource'

// The paginated endpoints use page/page_size (not skip/limit).
// Never present a repeated or incomplete page as the full set of choices.
export async function readAllPages(fetchPage, params = {}, isCurrent = () => true) {
  const pageSize = 100
  const rows = new Map()
  let count
  for (let page = 1; isCurrent(); page++) {
    const { items, total } = decodePage(await fetchPage({ ...params, page, page_size: pageSize }))
    if (!isCurrent()) return null
    const from = (page - 1) * pageSize
    if (page === 1) count = total
    if (count !== total || items.length !== Math.max(0, Math.min(pageSize, total - from))) {
      throw new Error('列表在读取时变化，请重新加载完整选项')
    }
    for (const item of items) {
      if (item.id == null || rows.has(item.id)) throw new Error('分页返回重复或缺失的编号，请重新读取')
      rows.set(item.id, item)
    }
    if (rows.size === total) return [...rows.values()]
  }
  return null
}
