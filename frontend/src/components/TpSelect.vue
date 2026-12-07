<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

const props = defineProps<{
  modelValue: string
  options: { value: string; label: string }[]
  label: string
}>()
const emit = defineEmits<{ (e: 'update:modelValue', v: string): void }>()

const open = ref(false)
const rootEl = ref<HTMLElement | null>(null)
const currentLabel = computed(
  () => props.options.find((o) => o.value === props.modelValue)?.label ?? props.modelValue,
)

function choose(v: string) {
  emit('update:modelValue', v)
  open.value = false
}
function onDocClick(e: MouseEvent) {
  if (rootEl.value && !rootEl.value.contains(e.target as Node)) open.value = false
}
function onKey(e: KeyboardEvent) {
  if (e.key === 'Escape') open.value = false
}
onMounted(() => {
  document.addEventListener('click', onDocClick)
  document.addEventListener('keydown', onKey)
})
onBeforeUnmount(() => {
  document.removeEventListener('click', onDocClick)
  document.removeEventListener('keydown', onKey)
})
</script>

<template>
  <div class="tp-select" ref="rootEl">
    <button
      type="button"
      class="tp-select-btn"
      :aria-label="label"
      :aria-expanded="open"
      aria-haspopup="listbox"
      @click="open = !open"
    >
      <span class="tp-select-value">{{ currentLabel }}</span>
      <svg
        class="tp-select-caret"
        :class="{ open }"
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        stroke-width="2"
        stroke-linecap="round"
        stroke-linejoin="round"
        width="12"
        height="12"
      >
        <path d="M6 9l6 6 6-6" />
      </svg>
    </button>
    <ul v-if="open" class="tp-select-menu" role="listbox" :aria-label="label">
      <li v-for="o in options" :key="o.value">
        <button
          type="button"
          role="option"
          class="tp-select-item"
          :class="{ 'is-active': o.value === modelValue }"
          :aria-selected="o.value === modelValue"
          @click="choose(o.value)"
        >
          {{ o.label }}
        </button>
      </li>
    </ul>
  </div>
</template>
