<script setup lang="ts">
/**
 * 批量打包下载确认弹窗：
 *
 * 解决"批量跑完不点进单首、直接点批量下载"的痛点：
 * 1. 全局策略 2 选 1（按段落规整 vs 逐小节精确）；
 * 2. 只拎出疑似半速曲（< 70 BPM，如《巴拉莱卡》57.5→59.0），弹窗内一键勾 ×2；
 * 3. 单首工程里单独保存过的速度偏好自动沿用。
 */
import { computed, ref, watch } from 'vue'
import { batchExportUrl, fetchBatchExportPreview } from '@/api'
import type { BatchExportPreview, BatchExportPreviewItem } from '@/types'

const props = defineProps<{
  jobIds: string[]
  batchTitle: string
}>()
const emit = defineEmits<{ close: [] }>()

const preview = ref<BatchExportPreview | null>(null)
const loading = ref(true)
const error = ref<string | null>(null)

/** 全局默认策略：推荐按段落规整（恒速 1 条、变速按段合并）。 */
const tempoMode = ref<'segmented' | 'auto'>('segmented')
/** 本次弹窗内针对疑似半速曲临时勾选的倍率覆盖（`jobId -> 2`）。 */
const scaleOverrides = ref<Record<string, number>>({})

function fmtBpm(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—'
  return String(Number(value.toFixed(1)))
}

function itemBpmLabel(item: BatchExportPreviewItem): string {
  const t = item.tempo
  if (!t || t.bpm === null) return '—'
  if (t.constant) return `${fmtBpm(t.bpm)} BPM`
  return `${fmtBpm(t.min_bpm)}–${fmtBpm(t.max_bpm)} BPM`
}

async function load(): Promise<void> {
  if (!props.jobIds.length) return
  loading.value = true
  error.value = null
  scaleOverrides.value = {}
  try {
    const body = await fetchBatchExportPreview(props.jobIds)
    preview.value = body
    // 如果某首在单首弹窗里已经存过 ×2，默认保持同步展示
    const initial: Record<string, number> = {}
    for (const item of body.items) {
      const savedScale = item.tempo?.prefs?.bpm_scale
      if (savedScale && savedScale !== 1) {
        initial[item.id] = savedScale
      }
    }
    scaleOverrides.value = initial
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc)
  } finally {
    loading.value = false
  }
}

watch(() => props.jobIds.join(','), load, { immediate: true })

const halftimeSuspects = computed(() =>
  (preview.value?.items ?? []).filter(
    (item) => item.available && item.tempo?.halftime_hint != null,
  ),
)

function toggleDouble(jobId: string): void {
  const next = { ...scaleOverrides.value }
  if (next[jobId] === 2) delete next[jobId]
  else next[jobId] = 2
  scaleOverrides.value = next
}

function download(): void {
  const url = batchExportUrl(props.jobIds, 'svp', [], {
    tempo_mode: tempoMode.value,
    scale_overrides: scaleOverrides.value,
  })
  window.location.href = url
  emit('close')
}
</script>

<template>
  <div class="modal-mask" @click.self="emit('close')">
    <div class="modal wide-sm">
      <div class="modal-head">
        <b>打包下载 SVP（{{ batchTitle }}）</b>
        <button class="modal-x" title="关闭" @click="emit('close')">×</button>
      </div>

      <p class="modal-sub">
        共 <b>{{ jobIds.length }}</b> 首已完成工程，将打成一份 ZIP（附 <code>_manifest.json</code> 清单）。
      </p>

      <div v-if="loading" class="modal-loading">正在检查各首速度信息…</div>
      <div v-else-if="error" class="modal-error">{{ error }}</div>

      <template v-else-if="preview">
        <div class="tempo-box">
          <div class="tempo-head">
            <b>全局速度策略</b>
            <span class="tempo-detected">
              {{ preview.summary.constant }} 首恒速 · {{ preview.summary.variable }} 首变速
            </span>
          </div>

          <label class="modal-row" :class="{ active: tempoMode === 'segmented' }">
            <input
              type="radio"
              name="batch-tempo-mode"
              value="segmented"
              :checked="tempoMode === 'segmented'"
              @change="tempoMode = 'segmented'"
            >
            <span class="mr-main">
              <b>按段落规整（推荐）</b>
              <small>恒速曲 1 条速度，变速曲按段落合并（消除实录微抖与碎片变速点）</small>
            </span>
          </label>

          <label class="modal-row" :class="{ active: tempoMode === 'auto' }">
            <input
              type="radio"
              name="batch-tempo-mode"
              value="auto"
              :checked="tempoMode === 'auto'"
              @change="tempoMode = 'auto'"
            >
            <span class="mr-main">
              <b>逐小节精确</b>
              <small>变速曲保留逐小节折叠速度表，严格贴合原音频零漂移</small>
            </span>
          </label>

          <div v-if="preview.summary.customized > 0" class="tempo-notice info">
            其中 {{ preview.summary.customized }} 首已在单首导出弹窗里自定义过速度，打包时将自动沿用各自设置。
          </div>
        </div>

        <div v-if="halftimeSuspects.length" class="tempo-box suspect-box">
          <div class="tempo-head">
            <b>疑似半速曲（{{ halftimeSuspects.length }} 首）</b>
            <span class="tempo-detected">速度偏低，可直接勾选 ×2 翻倍</span>
          </div>
          <div class="suspect-list">
            <div v-for="item in halftimeSuspects" :key="item.id" class="suspect-row">
              <span class="suspect-name" :title="item.name">{{ item.name }}</span>
              <span class="suspect-bpm">
                {{ itemBpmLabel(item) }}
                <template v-if="scaleOverrides[item.id] === 2 && item.tempo?.bpm">
                  → <b>{{ fmtBpm(item.tempo.bpm * 2) }}</b>
                </template>
              </span>
              <button
                type="button"
                class="pill"
                :class="{ on: scaleOverrides[item.id] === 2 }"
                @click="toggleDouble(item.id)"
              >
                ×2
              </button>
            </div>
          </div>
        </div>

        <div class="modal-foot">
          <span class="modal-sum">
            可导出 {{ preview.summary.available }} / {{ preview.summary.total }} 首
          </span>
          <button class="btn-secondary" @click="emit('close')">取消</button>
          <button
            class="btn-primary"
            :disabled="preview.summary.available === 0"
            @click="download"
          >
            打包下载 ZIP
          </button>
        </div>
      </template>
    </div>
  </div>
</template>
