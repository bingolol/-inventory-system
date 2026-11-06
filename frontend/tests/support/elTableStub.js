// 单测用 el-table / el-table-column 桩：逐行执行列的 default 作用域插槽，
// 让列模板（#default="{ row }"）在 happy-dom 里真实渲染；
// 没有 default 槽的 prop 列渲染 row[prop] 文本。
import { defineComponent, h, inject, provide } from 'vue'

const ROW_SCOPE = Symbol('stubTableRow')

const RowScopeProvider = defineComponent({
  name: 'StubRowScope',
  props: { row: { type: Object, required: true } },
  setup(props, { slots }) {
    provide(ROW_SCOPE, props.row)
    return () => slots.default?.() ?? []
  },
})

export const elTableStub = defineComponent({
  name: 'ElTableStub',
  props: { data: { type: Array, default: () => [] } },
  setup(props, { slots }) {
    return () => {
      if (!props.data.length && slots.empty) return h('div', { class: 'stub-table' }, slots.empty())
      return h('div', { class: 'stub-table' }, props.data.map((row, index) =>
        h('div', { class: 'stub-row', key: row?.id ?? index },
          [h(RowScopeProvider, { row }, () => (slots.default ? slots.default() : []))])))
    }
  },
})

export const elTableColumnStub = defineComponent({
  name: 'ElTableColumnStub',
  props: { prop: { type: String, default: '' }, label: { type: String, default: '' } },
  setup(props, { slots }) {
    const row = inject(ROW_SCOPE, null)
    return () => {
      if (row === null) return h('span', { class: 'stub-cell' })
      if (slots.default) return h('span', { class: 'stub-cell' }, slots.default({ row, $index: -1 }))
      return h('span', { class: 'stub-cell' }, String(row[props.prop] ?? ''))
    }
  },
})
