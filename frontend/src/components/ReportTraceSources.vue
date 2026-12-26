<template>
  <div v-if="sources.length" class="source-list">
    <table class="source-table">
      <thead><tr><th scope="col">原始记录</th><th scope="col">来源日期</th><th scope="col">金额</th></tr></thead>
      <tbody>
        <tr v-for="(source, index) in shown" :key="source.source_type + '-' + source.source_id + '-' + index"
          data-testid="trace-source-row">
          <th scope="row">
            <span class="source-kind">{{ sourceRefLabel(source.source_type, enums) }}</span>
            <span v-if="sourceIsGap(source)" class="source-gap" data-testid="trace-source-gap">{{ sourceGapText(source) }}</span>
            <a v-else-if="journalHref(source)" :href="journalHref(source)" target="_blank" rel="noopener"
              :aria-label="`查看凭证 ${sourceRefDisplay(source).text}（新窗口）`">{{ sourceRefDisplay(source).text }} ↗</a>
            <span v-else>{{ sourceRefDisplay(source).text }}</span>
          </th>
          <td>{{ source.period || '—' }}</td>
          <td><span class="source-money">{{ source.amount === null || source.amount === undefined
            ? '—' : `${displayAmount(source.amount)} 元` }}</span></td>
        </tr>
      </tbody>
    </table>
    <button v-if="sources.length > previewLimit" type="button" class="source-more" :aria-expanded="showAll"
      @click="showAll = !showAll">{{ showAll ? `收起至前 ${previewLimit} 条` : `展开全部 ${sources.length} 条来源` }}</button>
  </div>
  <p v-else class="source-empty">{{ emptyText }}</p>
</template>

<script setup>
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import { displayAmount, sourceRefDisplay, sourceRefLabel } from '../utils/reportFill'

const props = defineProps({
  sources: { type: Array, default: () => [] },
  enums: { type: Object, default: null },
  emptyText: { type: String, default: '没有可逐条核对的来源。' },
})
const previewLimit = 5
const showAll = ref(false)
const router = useRouter()
const shown = computed(() => showAll.value ? props.sources : props.sources.slice(0, previewLimit))

function sourceIsGap(source) {
  return sourceRefDisplay(source).gap || source?.found === false
}

function sourceGapText(source) {
  const display = sourceRefDisplay(source)
  if (source?.found === false) return `来源缺口：${display.text || '未找到原记录'}`
  return `来源缺口：${display.text}`
}

function journalHref(source) {
  const id = Number(source.source_id)
  if (source.source_type !== 'account_move' || !Number.isSafeInteger(id) || id <= 0
    || sourceRefDisplay(source).gap || source?.found === false) return ''
  // 复用账簿现有、受当前账本权限限制的凭证入口；不新开取数或改账接口。
  return router?.resolve({ path: '/finance/books', query: { tab: 'journal', move_id: id } }).href || ''
}
</script>

<style scoped>
.source-list { margin: 6px 0 2px; }
.source-table { width: 100%; border-collapse: collapse; font-size: 13px; line-height: 1.4; }
.source-table tr { border-bottom: 1px solid var(--el-border-color-lighter); }
.source-table th, .source-table td { padding: 5px 7px; text-align: left; }
.source-table thead { background: var(--el-fill-color-light); color: var(--el-text-color-secondary); }
.source-table tbody th { font-weight: 500; color: var(--el-text-color-primary); overflow-wrap: anywhere; }
.source-table th:last-child, .source-table td:last-child { text-align: right; }
.source-kind { display: inline-block; margin-right: 6px; font-size: 12px; color: var(--el-text-color-secondary); }
.source-money { white-space: nowrap; font-variant-numeric: tabular-nums; }
.source-gap { color: var(--warning); font-size: 12px; }
.source-table a, .source-more { color: var(--el-color-primary); text-decoration: underline; text-underline-offset: 3px; }
.source-more {
  border: 0; background: none; padding: 6px 5px; margin: 5px 0 0;
  min-height: 34px; font: inherit; font-size: 13px; cursor: pointer;
}
.source-table a:focus-visible, .source-more:focus-visible { outline: 2px solid var(--el-color-primary); outline-offset: 3px; }
.source-empty { margin: 6px 0; font-size: 13px; color: var(--el-text-color-secondary); }
@media (max-width: 600px) {
  .source-table th, .source-table td { padding: 5px 4px; }
  .source-table th:last-child, .source-table td:last-child { padding-right: 5px; }
}
</style>
