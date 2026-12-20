import labels from '../constants/journalMoveTypeLabels.json'

// 凭证 move_type 与来源 source_type 是不同字段。本表只供显示，不改 URL 或请求中的原值。
export const journalMoveTypeOptions = [
  { value: '', label: '全部' },
  ...Object.entries(labels).map(([value, label]) => ({ value, label })),
]

export function journalMoveTypeLabel(value) {
  if (!value) return '—'
  return Object.hasOwn(labels, value) ? labels[value] : `未识别类型（${value}）`
}
