/**
 * 列表接口的确定性等待：按接口路径与查询参数匹配 GET 响应，替代固定 sleep。
 *
 * 用法：先登记等待，再触发动作；参数值按字符串比较，传 null 表示该参数必须不存在。
 * 找不到匹配响应时按用例超时失败，不会静默放行。
 */
export function waitForListResponse(page, pathname, params = {}) {
  return page.waitForResponse(response => {
    if (response.request().method() !== 'GET') return false
    const url = new URL(response.url())
    if (url.pathname !== pathname) return false
    return Object.entries(params).every(([key, expected]) => (
      expected === null
        ? !url.searchParams.has(key)
        : url.searchParams.get(key) === String(expected)
    ))
  })
}
