<template>
  <div class="ff">
    <span class="fl" :style="labelStyle">{{ label }}</span>
    <div class="fc">
      <el-form-item v-if="prop" :prop="prop" class="ff-item">
        <slot />
      </el-form-item>
      <slot v-else />
    </div>
  </div>
</template>

<script setup>
const props = defineProps({
  label: { type: String, required: true },
  labelWidth: { type: String, default: '70px' },
  // 传入 prop 后由 el-form-item 包裹，接通 el-form :rules 的内联校验与错误提示
  prop: { type: String, default: '' }
})

const labelStyle = {
  minWidth: props.labelWidth
}
</script>

<style scoped>
.ff-item {
  margin-bottom: 0;
}
.ff-item :deep(.el-form-item__error) {
  position: static;
  padding-top: 2px;
}
</style>
