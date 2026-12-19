<template>
  <div v-if="entries.length > 1" class="section-nav" data-testid="section-nav">
    <a v-for="entry in entries" :key="entry.path" class="sn-item"
       :class="{ active: isActive(entry.path) }" :href="entry.path"
       @click.prevent="go(entry)">
      <el-icon><component :is="menuIcons[entry.icon]" /></el-icon>{{ entry.title }}
    </a>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { companyMenu, sectionOfPath } from '../composables/menuConfig'
import { menuIcons } from '../constants/menuIcons'
const route = useRoute(); const router = useRouter()
const section = computed(() => sectionOfPath(route.path, companyMenu))
const entries = computed(() => section.value?.children ?? [])
// 二级页高亮：精确或子路径命中；落地页本身不高亮任何二级项
const isActive = (path) => route.path === path || route.path.startsWith(path + '/')
function go(entry) { router.push({ path: entry.path, query: route.query }) }
</script>

<style scoped>
.section-nav { display: flex; gap: 6px; flex-wrap: wrap; padding: 0 0 14px; border-bottom: 1px solid var(--border-lighter); margin-bottom: 16px; }
.sn-item { display: inline-flex; align-items: center; gap: 5px; padding: 5px 12px; border-radius: 8px; font-size: 13px; color: var(--text-regular); text-decoration: none; border: 1px solid transparent; }
.sn-item:hover { background: var(--bg-hover); }
.sn-item.active { background: var(--primary-light); border-color: var(--primary); color: var(--primary); font-weight: 600; }
@media (min-width: 1024px) and (hover: hover) and (pointer: fine) {
  .section-nav {
    gap: var(--spacing-1) var(--spacing-2);
    padding-block-end: var(--spacing-2);
    margin-block-end: var(--spacing-3);
  }

  .sn-item {
    min-block-size: 34px;
  }

  .sn-item:focus-visible {
    outline: 2px solid var(--primary);
    outline-offset: 2px;
  }
}
</style>
