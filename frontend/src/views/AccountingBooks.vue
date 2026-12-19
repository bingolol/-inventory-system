<template>
  <el-card shadow="never">
    <template #header><PageHeader title="会计账簿" description="查单张凭证选凭证查询；核对某天所有科目的借贷合计选试算平衡表。" /></template>
    <el-tabs v-model="activeTab">
      <el-tab-pane label="凭证查询" name="journal"><JournalMoves /></el-tab-pane>
      <el-tab-pane label="试算平衡表" name="trial"><TrialBalance /></el-tab-pane>
    </el-tabs>
  </el-card>
</template>

<script setup>
import { ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import JournalMoves from './JournalMoves.vue'
import PageHeader from '../components/PageHeader.vue'
import TrialBalance from './TrialBalance.vue'
const route = useRoute()
const activeTab = ref(route.query.tab === 'trial' ? 'trial' : 'journal')
// 深链（如费用页「查看凭证」→ ?tab=journal&move_id=N）落到已打开的账簿页时，
// vue-router 复用本组件不重挂载，tab 要跟着 query 走
watch(() => route.query.tab, (tab) => {
  activeTab.value = tab === 'trial' ? 'trial' : 'journal'
})
</script>
