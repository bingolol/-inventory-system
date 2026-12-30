<template>
  <div>
    <el-button @click="openPending">待核盘点原次</el-button>
    <FilterBar hint="这里只查库存和盘点。实际采购到货从采购单处理，不用盘点替代入库。" @search="onSearch" @reset="onReset">
      <el-input v-model="searchKeyword" placeholder="搜索商品名称/编码" clearable style="width:220px" @clear="onSearch" @keyup.enter="onSearch">
        <template #prefix><el-icon><Search /></el-icon></template>
      </el-input>
      <el-select v-model="categoryFilter" placeholder="分类筛选" clearable style="width:140px" @change="onSearch">
        <el-option v-for="c in categories" :key="c" :label="c" :value="c" />
      </el-select>
      <el-switch v-model="alertOnly" active-text="仅显示预警" @change="onSearch" />
    </FilterBar>
    <el-table :data="list" stripe style="width:100%" v-loading="loading">
      <template #empty>
        <!-- 读取失败不得显示「暂无库存数据」：失败与确实没有数据是两件事 -->
        <el-empty v-if="listResource.status.value === 'error'" data-testid="inventory-section-error"
                  description="库存数据读取失败，不能当作没有库存">
          <el-button size="small" @click="loadData">重新加载</el-button>
        </el-empty>
        <el-empty v-else-if="listResource.status.value === 'loading'" description="取数中…" />
        <el-empty v-else description="暂无库存数据" />
      </template>
      <el-table-column prop="product_sku" label="编码" min-width="110" />
      <el-table-column prop="product_name" label="商品名称" min-width="140" />
      <el-table-column prop="product_category" label="分类" min-width="100" />
      <el-table-column prop="product_unit" label="单位" min-width="70" />
      <el-table-column label="当前库存" min-width="100">
        <template #default="{ row }">
          <span :class="{ 'negative-stock': row.quantity < 0, 'alert-stock': row.quantity >= 0 && row.is_alert }">{{ row.quantity }}</span>
        </template>
      </el-table-column>
      <el-table-column prop="min_stock" label="预警线" min-width="80" />
      <el-table-column label="预警" min-width="70">
        <template #default="{ row }">
          <span class="status-badge danger" v-if="row.quantity < 0">负库存</span>
          <span class="status-badge warning" v-else-if="row.is_alert">不足</span>
          <span class="status-badge success" v-else>正常</span>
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
          <el-button size="small" link type="primary" @click="showAdjust(row)">盘点</el-button>
        </template>
      </el-table-column>
    </el-table>
    <div class="pagination-bar">
      <el-pagination v-model:current-page="pagination.page.value" v-model:page-size="pagination.pageSize.value" :total="pagination.total.value" :page-sizes="[10,20,50,100]" layout="total, sizes, prev, pager, next" @current-change="pagination.onCurrentChange" @size-change="pagination.onSizeChange" />
    </div>

    <InventoryAdjustmentDialog v-model:visible="adjustVisible" :row="adjustRow" @saved="loadData"/>
  </div>
</template>

<script setup>
import InventoryAdjustmentDialog from './InventoryAdjustmentDialog.vue'
import { computed, ref } from 'vue'
import productsApi from '../api/products'
import { formatMoney } from '../utils/format'
import { handleError } from '../api/index'
import { useCategories } from '../composables/useCategories'
import { useAccountAwareData } from '../composables/useAccountAwareData'
import { usePagination } from '../composables/usePagination'
import { httpReadResource } from '../composables/readAdapters'
import { decodePage } from '../composables/readResource'
import { useAccountStore } from '../stores/account'
import FilterBar from './FilterBar.vue'

const accountStore = useAccountStore()
const alertOnly = ref(false)
const searchKeyword = ref('')
const categoryFilter = ref('')
const pagination = usePagination({ defaultPageSize: 20, onPageChange: loadData })
const { categories, loadCategories } = useCategories()
const adjustVisible = ref(false)
const adjustRow=ref(null)

// 库存列表：读取走取数资源。原先失败只弹 toast、表格留空，用户看到的是空表。
const listParams = () => {
  const params = { page: pagination.page.value, page_size: pagination.pageSize.value, alert_only: alertOnly.value }
  if (searchKeyword.value) params.search = searchKeyword.value
  if (categoryFilter.value) params.category = categoryFilter.value
  return params
}
const listResource = httpReadResource({
  request: scope => productsApi.getInventory(listParams(),scope),
  decode: (raw) => decodePage(raw, { label: '库存列表' }),
  isEmpty: (pageData) => pageData.items.length === 0,
  key: () => `${accountStore.currentAccountId}|${JSON.stringify(listParams())}`,
  label: '库存列表',
})
const list = computed(() => (listResource.status.value === 'success' ? listResource.data.value.items : []))
const loading = computed(() => listResource.status.value === 'loading')

async function loadData() {
  const current=await listResource.reload()
  if(!current&&listResource.status.value!=='error')return false
  if (listResource.status.value === 'error') {
    handleError(listResource.error.value, { defaultMsg: '加载库存数据失败，请检查网络连接' })
    pagination.total.value = 0
    return
  }
  if(listResource.status.value!=='success')return false
  pagination.total.value=listResource.data.value.total
  return true
}

function onSearch() {
  pagination.resetPage()
  loadData()
}

function onReset() {
  searchKeyword.value = ''
  categoryFilter.value = ''
  alertOnly.value = false
  pagination.resetPage()
  loadData()
}

const showAdjust=(row)=>{adjustRow.value=row;adjustVisible.value=true}
const openPending=()=>{adjustRow.value=null;adjustVisible.value=true}

useAccountAwareData(loadData)
loadCategories()
</script>

<style scoped>
.inv-group { background: var(--bg-elevated); border: 1px solid var(--border-lighter); border-left: 4px solid; border-radius: 12px; overflow: hidden; }
.inv-group-header { padding: 12px 16px 4px; }
.inv-group-tag { display: inline-block; padding: 2px 12px; border-radius: 9999px; font-size: 12px; font-weight: 600; letter-spacing: 0.5px; }
.inv-group-body { padding: 4px 16px 12px; display: flex; flex-direction: column; gap: 10px; }
.inv-field { display: flex; align-items: center; gap: 12px; }
.inv-label { font-size: 13px; color: var(--text-regular); flex-shrink: 0; }
</style>
