<template>
  <div>
    <el-card shadow="never">
      <template #header>
        <PageHeader title="库存管理" description="先找到商品并比较当前库存和预警线；实际数量有差异，再进入这一项盘点。" >
          <template #actions>
            <el-dropdown>
              <el-button><el-icon><Download /></el-icon> 导出</el-button>
              <template #dropdown>
                <el-dropdown-menu>
                  <el-dropdown-item @click="exportData('excel')">Excel</el-dropdown-item>
                  <el-dropdown-item @click="exportData('csv')">CSV</el-dropdown-item>
                </el-dropdown-menu>
              </template>
            </el-dropdown>
          </template>
        </PageHeader>
      </template>
      <FilterBar hint="仅显示预警时，列表不是全部库存。低于预警线不等于要改库存。" @search="loadData" @reset="resetFilters">
        <el-input v-model="filters.search" placeholder="搜索商品名称/编码" clearable style="width:220px" @clear="loadData" @keyup.enter="loadData">
          <template #prefix><el-icon><Search /></el-icon></template>
        </el-input>
        <el-select v-model="filters.category" placeholder="分类筛选" clearable style="width:140px" @change="loadData">
          <el-option v-for="c in categories" :key="c" :label="c" :value="c" />
        </el-select>
        <el-switch v-model="filters.alert_only" active-text="仅显示预警" @change="loadData" />
      </FilterBar>
      <el-table :data="list" v-loading="loading" stripe style="width:100%" :row-class-name="productRowClass">
        <template #empty>
          <ReadFeedback :status="status" empty :data-testid="status === RESOURCE_ERROR ? 'list-error' : undefined"
            error-text="库存数据读取失败，不能当作没有库存" empty-text="暂无库存数据" @retry="loadData" />
        </template>
        <el-table-column prop="product_sku" label="编码" min-width="110" />
        <el-table-column prop="product_name" label="商品名称" min-width="140" />
        <el-table-column prop="product_category" label="分类" min-width="100" />
        <el-table-column prop="product_unit" label="单位" min-width="70" />
        <el-table-column label="当前库存" min-width="100">
          <template #default="{ row }">
            <span :class="{ 'negative-stock': row.quantity < 0, 'alert-stock': row.quantity >= 0 && row.is_alert }">
              {{ row.quantity }}
            </span>
          </template>
        </el-table-column>
        <el-table-column prop="min_stock" label="预警线" min-width="80" />
        <el-table-column label="预警" min-width="70">
          <template #default="{ row }">
            <StatusTag v-if="row.quantity < 0" status="negative" color="danger" label="负库存" />
            <StatusTag v-else-if="row.is_alert" status="alert" color="warning" label="不足" />
            <StatusTag v-else status="normal" color="success" label="正常" />
          </template>
        </el-table-column>
        <el-table-column prop="purchase_price" label="进价" min-width="110" align="right">
          <template #default="{ row }"><span class="money">¥{{ formatMoney(row.purchase_price) }}</span></template>
        </el-table-column>
        <el-table-column prop="sale_price" label="售价" min-width="110" align="right">
          <template #default="{ row }"><span class="money">¥{{ formatMoney(row.sale_price) }}</span></template>
        </el-table-column>
        <el-table-column label="库存价值" min-width="120" align="right">
          <template #default="{ row }"><span class="money">¥{{ formatMoney(row.total_value ?? 0) }}</span></template>
        </el-table-column>
        <el-table-column label="操作" width="100" fixed="right">
          <template #default="{ row }">
            <ActionColumn :actions="[{ key: 'adjust', label: '盘点' }]" @click="(key) => { if (key === 'adjust') showAdjust(row) }" />
          </template>
        </el-table-column>
      </el-table>
      <div class="pagination-bar">
        <el-pagination v-model:current-page="pagination.page.value" v-model:page-size="pagination.pageSize.value" :total="pagination.total.value" :page-sizes="[10,20,50,100]" layout="total, sizes, prev, pager, next" @current-change="loadData" @size-change="pagination.onSizeChange" />
      </div>
    </el-card>

    <el-dialog v-model="adjustVisible" title="库存盘点调整" width="450px" destroy-on-close>
      <FlowGuidance data-testid="stock-ledger-count-next" title="核对这件商品的实际库存总数" check>
        填盘点后的数量，不填增减差额。数量差异和原因要同时清楚，确认前不要把盘点当成出入库单。
      </FlowGuidance>
      <el-form :model="adjustForm" label-width="80px">
        <el-form-item label="商品">
          <span style="font-weight:600;">{{ adjustForm.product_name }}</span>
        </el-form-item>
        <el-form-item label="当前库存">
          <span :class="{ 'negative-stock': adjustForm.current_quantity < 0 }">{{ adjustForm.current_quantity }}</span>
        </el-form-item>
        <el-form-item label="新库存量" required>
          <el-input-number v-model="adjustForm.quantity" style="width:100%" />
        </el-form-item>
        <el-form-item label="调整原因" required>
          <el-input v-model="adjustForm.reason" type="textarea" :rows="2" placeholder="请填写调整原因，如：盘盈、盘亏、损坏、过期、丢失、纠错等" />
        </el-form-item>
        <el-alert v-if="adjustForm.quantity < 0" title="注意：将产生负库存" type="warning" :closable="false" show-icon style="margin-top:8px" />
      </el-form>
      <template #footer>
        <p v-if="desktopVisuals" class="page-action-hint">把实物数量和调整原因核对清楚。最终确认后才改变库存。</p>
        <el-button @click="adjustVisible = false">取消</el-button>
        <el-popconfirm
          :title="stockCountDecision(adjustForm)"
          :width="308"
          popper-class="decision-review-popper"
          confirm-button-text="确认盘点"
          cancel-button-text="继续核对"
          @confirm="handleAdjust"
        >
          <template #reference>
            <el-button type="primary" :disabled="!adjustForm.reason || adjustForm.quantity === adjustForm.current_quantity">确认调整</el-button>
          </template>
        </el-popconfirm>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import FlowGuidance from '../components/FlowGuidance.vue'
import { ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { Download, Search } from '@element-plus/icons-vue'
import productsApi from '../api/products'
import exportApi from '../api/export'
import { formatMoney } from '../utils/format'
import { stockCountDecision } from '../utils/decisionCopy'
import { handleError } from '../api/index'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { useCategories } from '../composables/useCategories'
import { useList } from '../composables/useList'
import PageHeader from '../components/PageHeader.vue'
import StatusTag from '../components/StatusTag.vue'
import FilterBar from '../components/FilterBar.vue'
import ReadFeedback from '../components/ReadFeedback.vue'
import { RESOURCE_ERROR } from '../composables/readResource'
import { useDesktopVisuals } from '../composables/useDesktopVisuals'

const desktopVisuals = useDesktopVisuals()
import ActionColumn from '../components/ActionColumn.vue'

// 待办直达：/inventory-goods?tab=inventory&product=<id>，focusProductId 由
// InventoryGoods（唯一宿主）透传；定位失败显式警告，不静默。
const props = defineProps({ focusProductId: { type: Number, default: null } })

const { list, loading, status, filters, pagination, loadData, reset } = useList({
  api: productsApi,
  method: 'getInventory',
  defaultFilters: { search: '', category: '', alert_only: false },
  buildParams: (f) => {
    const params = { alert_only: f.alert_only }
    if (f.search) params.search = f.search
    if (f.category) params.category = f.category
    return params
  },
  onError: (e) => handleError(e, { defaultMsg: '加载库存数据失败，请检查网络连接' })
})

const resetFilters = () => reset()

const highlightProductId = ref(null)
let locatedProductId = null
// 触发时机：列表每次加载完都尝试（首次进入时参数已在、列表还没回来）；
// 定位按参数值只消费一次——翻页/重查不重复警告，重新带参进入才重试
watch([list, () => props.focusProductId], () => {
  const id = props.focusProductId
  if (id === null || id === locatedProductId) return
  locatedProductId = id
  const row = list.value.find(item => item.product_id === id)
  if (!row) {
    ElMessage.warning(`待定位的商品 #${id} 不在当前库存列表，可能不在当前页或没有库存记录；请搜索或翻页查找。`)
    return
  }
  highlightProductId.value = id
})

function productRowClass({ row }) {
  return highlightProductId.value !== null && row.product_id === highlightProductId.value ? 'row-focus' : ''
}

const { categories, loadCategories } = useCategories()
const adjustVisible = ref(false)
const adjustForm = ref({ product_id: null, product_name: '', current_quantity: 0, quantity: 0, reason: '' })

const showAdjust = (row) => {
  adjustForm.value = {
    product_id: row.product_id,
    product_name: row.product_name,
    current_quantity: Number(row.quantity) || 0,
    quantity: Number(row.quantity) || 0,
    reason: ''
  }
  adjustVisible.value = true
}

const handleAdjust = async () => {
  try {
    await productsApi.adjustInventory(adjustForm.value.product_id, { quantity: adjustForm.value.quantity, reason: adjustForm.value.reason })
    ElMessage.success('库存已调整')
    adjustVisible.value = false
    loadData()
  } catch (e) { handleError(e, { defaultMsg: '调整失败，请检查输入数量是否正确' }) }
}

const exportData = async (format) => {
  try {
    const params = { alert_only: filters.value.alert_only }
    if (filters.value.search) params.search = filters.value.search
    if (filters.value.category) params.category = filters.value.category
    await exportApi.exportFile('inventory', format, params)
  } catch (e) { handleError(e, { defaultMsg: '导出失败，请检查文件权限和磁盘空间' }) }
}

useAccountAwareData(loadData)
loadCategories()
</script>

<style scoped>
:deep(tr.row-focus > td.el-table__cell) { background-color: var(--warning-light) !important; }
</style>
