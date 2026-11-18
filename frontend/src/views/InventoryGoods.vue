<template>
  <el-card shadow="never">
    <template #header><div class="card-header"><span class="page-title">库存商品</span></div></template>
    <el-tabs v-model="activeTab">
      <el-tab-pane label="商品目录" name="products"><Products /></el-tab-pane>
      <el-tab-pane label="库存明细" name="inventory"><Inventory :focus-product-id="focusProductId" /></el-tab-pane>
    </el-tabs>
  </el-card>
</template>

<script setup>
import { ref, computed, watch } from 'vue'
import { useRoute } from 'vue-router'
import Products from './Products.vue'
import Inventory from './Inventory.vue'

// 待办直达：/inventory-goods?tab=inventory&product=<id>。tab 白名单切换，
// product 透传给库存明细做定位高亮；定位失败在明细列表里显式警告，不静默。
const route = useRoute()
const VALID_TABS = ['products', 'inventory']
const activeTab = ref(VALID_TABS.includes(route.query.tab) ? route.query.tab : 'products')
// 已在本页时再点待办，query 变化也要跟随切换
watch(() => route.query.tab, (tab) => {
  if (VALID_TABS.includes(tab)) activeTab.value = tab
})

function queryProductId() {
  const id = Number(route.query.product)
  return Number.isInteger(id) && id > 0 ? id : null
}
const focusProductId = computed(queryProductId)
</script>
