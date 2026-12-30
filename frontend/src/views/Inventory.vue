<template>
  <div>
    <el-card shadow="never">
      <template #header>
        <PageHeader title="库存管理" description="先找到商品并比较当前库存和预警线；实际数量有差异，再进入这一项盘点。" >
          <template #actions>
            <el-button @click="openPending">待核盘点原次</el-button>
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
          <template #default="{ row }"><span class="money">¥{{ row.total_value==null?'待核':formatMoney(row.total_value) }}</span></template>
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

    <InventoryAdjustmentDialog v-model:visible="adjustVisible" :row="adjustRow" @saved="loadData"/>
  </div>
</template>

<script setup>
import InventoryAdjustmentDialog from '../components/InventoryAdjustmentDialog.vue'
import { ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { Download, Search } from '@element-plus/icons-vue'
import productsApi from '../api/products'
import exportApi from '../api/export'
import { formatMoney } from '../utils/format'
import { handleError } from '../api/index'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { useCategories } from '../composables/useCategories'
import { useList } from '../composables/useList'
import PageHeader from '../components/PageHeader.vue'
import StatusTag from '../components/StatusTag.vue'
import FilterBar from '../components/FilterBar.vue'
import ReadFeedback from '../components/ReadFeedback.vue'
import { RESOURCE_ERROR } from '../composables/readResource'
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
const adjustRow=ref(null)

const showAdjust=(row)=>{adjustRow.value=row;adjustVisible.value=true}
const openPending=()=>{adjustRow.value=null;adjustVisible.value=true}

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
