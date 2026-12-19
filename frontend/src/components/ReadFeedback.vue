<template>
  <div v-if="status === RESOURCE_ERROR" class="read-feedback read-feedback-error" role="alert">
    <span>{{ errorText }}</span>
    <el-button size="small" link type="primary" @click="$emit('retry')">{{ retryText }}</el-button>
  </div>
  <div v-else-if="status === RESOURCE_LOADING" class="read-feedback" role="status">{{ loadingText }}</div>
  <div v-else-if="status === RESOURCE_SUCCESS && empty" class="read-feedback" role="status">{{ emptyText }}</div>
</template>

<script setup>
import { READ_PENDING_TEXT, RESOURCE_ERROR, RESOURCE_LOADING, RESOURCE_SUCCESS } from '../composables/readResource'

defineProps({
  status: { type: String, required: true },
  empty: { type: Boolean, default: false },
  loadingText: { type: String, default: READ_PENDING_TEXT },
  errorText: { type: String, required: true },
  emptyText: { type: String, required: true },
  retryText: { type: String, default: '重新加载' },
})
defineEmits(['retry'])
</script>

<style scoped>
.read-feedback {
  display: flex;
  align-items: center;
  justify-content: center;
  flex-wrap: wrap;
  text-align: center;
  gap: var(--spacing-2);
  padding: var(--spacing-4);
  color: var(--text-secondary);
}
.read-feedback-error { color: var(--danger); }
</style>
