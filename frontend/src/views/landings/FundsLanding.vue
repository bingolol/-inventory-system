<template>
  <div class="landing" v-loading="true" element-loading-text="正在打开资金与对账…"></div>
</template>

<script setup>
import { onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { findSection } from '../../composables/menuConfig'
const router = useRouter()
onMounted(() => {
  const first = findSection('funds')?.children?.[0]
  router.replace(first ? { path: first.path } : '/')
})
</script>

<style scoped>.landing { min-height: 40vh; }</style>
