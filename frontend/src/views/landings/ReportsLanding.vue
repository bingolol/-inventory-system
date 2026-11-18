<template>
  <div class="landing" v-loading="true" element-loading-text="正在打开报表与办税…"></div>
</template>

<script setup>
import { onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { findSection } from '../../composables/menuConfig'
const router = useRouter()
onMounted(() => {
  const first = findSection('reports')?.children?.[0]
  router.replace(first ? { path: first.path } : '/')
})
</script>

<style scoped>.landing { min-height: 40vh; }</style>
