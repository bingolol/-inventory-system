// 侧栏高亮匹配：在菜单路径里选出与当前路径匹配的那一个。
// 规则：当前路径等于入口路径，或以其为前缀（子页面保持点亮）；
// 多个候选时取最长——精确匹配的路径必然比它的任何前缀长，天然实现"精确优先"，
// 互为前缀的入口不会同时点亮。
export function matchMenuPath(paths, current) {
  const candidates = paths.filter(p => p === current || (p !== '/' && current.startsWith(`${p}/`)))
  if (candidates.length === 0) return null
  return candidates.reduce((a, b) => (b.length > a.length ? b : a))
}
