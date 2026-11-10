<template>
  <el-input-number
    ref="root"
    :model-value="modelValue"
    v-bind="forwardAttrs"
    @update:model-value="onModelUpdate"
  />
</template>

<script setup>
/**
 * 数字输入共享封装：修 el-input-number「显示与数据脱节」。
 *
 * Element Plus 的 el-input-number 在「正在输入、尚未 blur」期间内部持有
 * userInput（输入框里的原始文本），此时外部程序化改 modelValue 会被它忽略：
 * 显示停在旧文本，blur 时还会拿旧文本回写 modelValue 覆盖外部新值——
 * 表现为「框里显示 1、小计按 100 算」这类显示-数据不一致。
 *
 * 本封装在外部值变化且输入框持有焦点时，把新值写进原生 input 并派发
 * input 事件，让 el-input-number 走自己的 handleInput 路径重新接住：
 * 显示、内部 userInput、modelValue 三者保持一致；未持焦时 Element Plus
 * 自身的 modelValue watch 会同步显示，不做干预。
 *
 * watch 用 flush:'post'：DOM 写入必须发生在 Vue 本轮重渲染之后，
 * 否则 EP 用旧 userInput 渲染的补丁会把刚写入的值踩回去。
 */
import { computed, ref, useAttrs, watch } from 'vue'

defineOptions({ name: 'NumberInput', inheritAttrs: false })

const props = defineProps({
  modelValue: { type: Number, default: undefined },
})
const emit = defineEmits(['update:modelValue'])

const attrs = useAttrs()
// update:modelValue 由本组件接管（区分用户输入回声与外部改值），其余属性与
// 监听（min/precision/size/onChange/onBlur…）原样透传给 el-input-number
const forwardAttrs = computed(() => {
  const rest = { ...attrs }
  delete rest['onUpdate:modelValue']
  return rest
})

const root = ref(null)
// 本组件最后一次经 el-input-number 发出的值；与 props.modelValue 相同说明
// 是用户输入的回声，不同说明是外部程序化改值
let lastEmitted = props.modelValue

function nativeInput() {
  return root.value?.$el?.querySelector('input')
}

function onModelUpdate(value) {
  lastEmitted = value
  emit('update:modelValue', value)
}

watch(() => props.modelValue, (value) => {
  if (value === lastEmitted) return
  lastEmitted = value
  const input = nativeInput()
  if (!input || document.activeElement !== input) return
  const precision = attrs.precision
  const text = (typeof precision === 'number' && Number.isFinite(value))
    ? Number(value).toFixed(precision)
    : String(value ?? '')
  input.value = text
  input.dispatchEvent(new Event('input', { bubbles: true }))
}, { flush: 'post' })
</script>
