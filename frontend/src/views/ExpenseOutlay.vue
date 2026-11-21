<template>
  <el-card shadow="never">
    <template #header><div class="card-header"><span class="page-title">费用支出</span></div></template>
    <el-tabs v-model="activeTab">
      <el-tab-pane label="费用管理" name="expenses"><Expenses /></el-tab-pane>
    </el-tabs>
  </el-card>
</template>

<script setup>
import { ref } from 'vue'
import Expenses from './Expenses.vue'
const activeTab = ref('expenses')
</script>
