<template>
  <div v-if="desktopVisuals" class="flow-guidance" :class="{ 'flow-guidance-check': check }">
    <strong>{{ title }}</strong>
    <div class="flow-guidance-body"><slot /></div>
  </div>
</template>

<script setup>
import { useDesktopVisuals } from '../composables/useDesktopVisuals'

defineProps({
  title: { type: String, required: true },
  check: { type: Boolean, default: false },
})
const desktopVisuals = useDesktopVisuals()
</script>

<style scoped>
.flow-guidance {
  display: grid;
  gap: var(--spacing-1);
  margin-block-end: var(--spacing-3);
  padding: var(--spacing-2) var(--spacing-3);
  border: 1px solid var(--border-light);
  border-inline-start: 3px solid var(--primary);
  border-radius: var(--radius-sm);
  background: var(--paper-sheet);
}
.flow-guidance strong { color: var(--text-primary); }
.flow-guidance-body { color: var(--text-secondary); line-height: 1.5; }
.flow-guidance-check { border-inline-start-color: var(--warning); }
</style>
