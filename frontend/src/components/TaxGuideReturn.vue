<template>
  <aside v-if="visible" class="tax-guide-return" aria-label="返回办税引导">
    <span>正在核对：{{ period }} · {{ title }}。明细范围以本页筛选为准。</span>
    <RouterLink :to="{ path: '/period-end-tax', query: { tab: 'guide', guidePeriod: period, guideTopic: topic } }">返回引导并重新核对 →</RouterLink>
  </aside>
</template>
<script setup>
import { computed } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import { taxGuides } from '../constants/taxGuides'
import { validGuidePeriod, guideTopics } from '../utils/taxGuideContext'
const route = useRoute()
const period = computed(() => route.query.guidePeriod)
const topic = computed(() => route.query.guideTopic)
const title = computed(() => taxGuides.find(item => item.id === topic.value)?.title)
const visible = computed(() => {
  const periodEndTab = route.query.tab || 'tax'
  return validGuidePeriod(period.value) && guideTopics.includes(topic.value)
    && !(route.path === '/period-end-tax' && periodEndTab !== 'tax')
})
</script>
<style scoped>
.tax-guide-return { display: flex; flex-wrap: wrap; gap: 10px 24px; align-items: center; justify-content: space-between; padding: 12px 16px; margin-bottom: 16px; border-left: 3px solid var(--primary); background: var(--primary-lighter); color: var(--text-regular); font-size: 13px; }
a { color: var(--primary-dark); text-decoration: underline; text-underline-offset: 3px; }
</style>
