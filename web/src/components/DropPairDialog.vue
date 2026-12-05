<script setup lang="ts">
import { ref, watch } from 'vue'

const props = defineProps<{
  mix: File
  stem: File
  hint?: string
}>()

const emit = defineEmits<{
  confirm: [mix: File, stem: File]
  batch: [files: File[]]
  cancel: []
}>()

const curMix = ref<File>(props.mix)
const curStem = ref<File>(props.stem)

watch(
  () => [props.mix, props.stem] as const,
  ([m, s]) => {
    curMix.value = m
    curStem.value = s
  },
)

function swap(): void {
  const tmp = curMix.value
  curMix.value = curStem.value
  curStem.value = tmp
}

function onKey(event: KeyboardEvent): void {
  if (event.key === 'Escape') emit('cancel')
}
</script>

<template>
  <div class="modal-mask" @click.self="emit('cancel')" @keydown="onKey">
    <div class="modal-card" role="dialog" aria-modal="true" style="max-width: 480px;">
      <div class="modal-title">检测到 2 个音频文件</div>
      <p class="modal-body" style="margin-bottom: 12px;">
        请确认这两个文件的用途（如果原曲和干声放反了，点下方「互换」即可）：
      </p>

      <div style="display: flex; flex-direction: column; gap: 8px; margin-bottom: 12px; padding: 10px 12px; border-radius: 8px; background: var(--bg-soft, rgba(128,128,128,0.08));">
        <div style="display: flex; align-items: center; gap: 8px;">
          <span style="min-width: 72px; font-weight: 600; font-size: 12px;">混音原曲</span>
          <span style="flex: 1; font-size: 13px; word-break: break-all;">{{ curMix.name }}</span>
        </div>
        <div style="display: flex; align-items: center; gap: 8px;">
          <span style="min-width: 72px; font-weight: 600; font-size: 12px;">人声干声</span>
          <span style="flex: 1; font-size: 13px; word-break: break-all;">{{ curStem.name }}</span>
        </div>
        <div style="display: flex; justify-content: flex-end; margin-top: 2px;">
          <button type="button" class="btn-secondary" @click="swap">⇄ 互换原曲 / 干声</button>
        </div>
      </div>

      <p v-if="hint" class="modal-note" style="margin-bottom: 12px;">{{ hint }}</p>

      <div class="modal-actions" style="flex-wrap: wrap; gap: 8px;">
        <button type="button" class="btn-secondary" @click="emit('cancel')">取消</button>
        <button type="button" class="btn-secondary" @click="emit('batch', [curMix, curStem])">
          两首原曲 · 走批量
        </button>
        <button type="button" class="btn-primary" @click="emit('confirm', curMix, curStem)">
          按原曲 + 干声新建
        </button>
      </div>
    </div>
  </div>
</template>
