<template>
  <div class="card-header" data-testid="page-header">
    <div class="page-header-copy">
      <span class="page-title" data-testid="page-title">{{ title }}</span>
      <p v-if="description && desktopVisuals" class="page-action-hint">{{ description }}</p>
    </div>
    <div class="card-header-actions" data-testid="page-header-actions">
      <slot name="actions" />
    </div>
  </div>
</template>

<script setup>
import { useDesktopVisuals } from '../composables/useDesktopVisuals'

const desktopVisuals = useDesktopVisuals()
defineProps({
  title: { type: String, required: true },
  description: { type: String, default: '' }
})
</script>
