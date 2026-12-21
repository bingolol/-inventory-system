import { describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { ElMessage } from 'element-plus'
import ReportFillList from '../../src/components/ReportFillList.vue'
import { copyText } from '../../src/utils/reportFill'

vi.mock('../../src/utils/reportFill', async (importOriginal) => {
  const actual = await importOriginal()
  return { ...actual, copyText: vi.fn() }
})

const ElTableStub = {
  name: 'ElTableStub',
  props: { data: { type: Array, default: () => [] } },
  provide() { return { tableData: () => this.data } },
  template: '<div><slot /></div>',
}
const ElTableColumnStub = {
  name: 'ElTableColumnStub',
  inject: { tableData: { from: 'tableData', default: () => () => [] } },
  props: ['label'],
  template: '<div class="col" :data-label="label"><span v-for="row in tableData()" :key="row.line_no" class="cell"><slot :row="row" /></span></div>',
}

const fill = {
  period_start: '2026-01-01',
  period_end: '2026-12-31',
  unit: '元',
  counts: { rows: 1, changed: 0, pending: 1, warning_cells: 0 },
  rows: [{
    line_no: 12,
    statement_label: '利润表（会小企02表）',
    name: '其中：商品维修费',
    column_label: '本年累计',
    unit: '元',
    suggested_value: null,
    value_status: 'pending',
    source_summary: '待确认',
    source_links: [],
    trace: {},
    reason: '待确认：金额未知或来源未细分，不能当作0',
  }],
}

const stubs = {
  StatCards: true,
  'el-empty': true,
  'el-table': ElTableStub,
  'el-table-column': ElTableColumnStub,
  'el-select': { template: '<div><slot /></div>' },
  'el-option': true,
  'el-input': true,
  'el-button': { template: '<button><slot /></button>' },
}

describe('照填清单待确认值', () => {
  it('建议值列只显示一次“待确认”，不再重复状态标签', () => {
    const wrapper = mount(ReportFillList, {
      props: { fill },
      global: { stubs },
    })
    const valueColumn = wrapper.get('[data-label="建议值"]')
    const text = valueColumn.text()
    expect((text.match(/待确认/g) || []).length).toBe(1)
    expect(text).toContain('待确认')
    wrapper.unmount()
  })
})

describe('照填清单复制失败提示（#433）', () => {
  it('复制失败只弹一次错误，不再在统一报错后重复提示', async () => {
    copyText.mockRejectedValueOnce(new Error(''))
    const errorSpy = vi.spyOn(ElMessage, 'error').mockImplementation(() => {})
    const wrapper = mount(ReportFillList, {
      props: { fill },
      global: { stubs },
    })
    await wrapper.findAll('button').find(btn => btn.text().includes('复制清单')).trigger('click')
    await flushPromises()
    expect(errorSpy).toHaveBeenCalledTimes(1)
    expect(errorSpy).toHaveBeenCalledWith('复制失败，请手动选择表格内容')
    errorSpy.mockRestore()
    wrapper.unmount()
  })
})
