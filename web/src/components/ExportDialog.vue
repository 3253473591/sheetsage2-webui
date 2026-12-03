<script setup lang="ts">
/**
 * 下载弹窗：勾选 SVP 里要装的内容 + 速度导出设置。
 *
 * 为什么要有弹窗：人声 / 乐器 / 和弦三组内容都能进 SVP，但代价不一样——
 * **和弦一轨只能有一个音**，所以选它就会多拆出好几轨（实测《光芒》4 轨）。
 * 默认只勾人声（扒谱 + 歌词的成果），乐器与和弦要用户明确点头才加。
 *
 * 速度设置支持：
 * - 独立倍率（÷2 / 1× / ×2）：翻倍或减半记谱，不破坏原有变速结构；
 * - 三种模式：自动（默认）/ 按段落规整（消除实录微抖与碎片点）/ 锁定恒速（保秒数重排）。
 */
import { computed, ref, watch } from 'vue'
import { fetchExports, midiUrl, svpUrl } from '@/api'
import { formatClock } from '@/format'
import type { ExportOptions, TempoExportMode } from '@/types'

const BPM_MIN = 30
const BPM_MAX = 300

const props = defineProps<{ jobId: string; jobName: string }>()
const emit = defineEmits<{ close: [] }>()

const data = ref<ExportOptions | null>(null)
const checked = ref<string[]>([])
const error = ref<string | null>(null)
const loading = ref(true)

const tempoMode = ref<TempoExportMode>('auto')
const bpmScale = ref<number>(1)
const manualBpmInput = ref<string>('')

function fmtBpm(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—'
  return String(Number(value.toFixed(2)))
}

async function load(): Promise<void> {
  loading.value = true
  error.value = null
  try {
    const body = await fetchExports(props.jobId)
    data.value = body
    // 默认勾选由后端说了算（目前只有人声）
    checked.value = body.parts
      .filter((part) => part.default && part.available)
      .map((part) => part.key)
    // 恢复上次该工程保存的速度偏好
    const prefs = body.tempo?.prefs
    tempoMode.value = prefs?.tempo_mode ?? 'auto'
    bpmScale.value = prefs?.bpm_scale ?? 1
    const fallbackBpm = body.tempo?.suggested_constant ?? body.tempo?.bpm
    manualBpmInput.value = prefs?.manual_bpm != null
      ? fmtBpm(prefs.manual_bpm)
      : (fallbackBpm != null ? fmtBpm(Math.round(fallbackBpm)) : '')
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc)
  } finally {
    loading.value = false
  }
}

watch(() => props.jobId, load, { immediate: true })

const selected = computed(() =>
  (data.value?.parts ?? []).filter((part) => checked.value.includes(part.key)),
)
const totalNotes = computed(() => selected.value.reduce((sum, part) => sum + part.notes, 0))
const totalTracks = computed(() => selected.value.reduce((sum, part) => sum + part.tracks, 0))

const tempo = computed(() => data.value?.tempo ?? null)
const showSegmentedOption = computed(() => {
  const t = tempo.value
  if (!t) return false
  return !t.constant || t.exact_points > 1
})

const parsedManualBpm = computed<number | null>(() => {
  const raw = manualBpmInput.value.trim()
  if (!raw) return null
  const num = Number(raw)
  return Number.isFinite(num) ? num : null
})

const manualBpmInvalid = computed<string | null>(() => {
  if (tempoMode.value !== 'constant') return null
  const val = parsedManualBpm.value
  if (val === null) return '请输入有效的 BPM 数值'
  if (val < BPM_MIN || val > BPM_MAX) return `BPM 需在 ${BPM_MIN}–${BPM_MAX} 之间`
  return null
})

const canDownload = computed(() => selected.value.length > 0 && !manualBpmInvalid.value)

/** 识别结果一行摘要（给用户看清有没有变速、在哪切换）。 */
const detectedSummary = computed(() => {
  const t = tempo.value
  if (!t || t.bpm === null) return '未识别到速度'
  const scale = tempoMode.value === 'constant' ? 1 : bpmScale.value
  if (t.constant) {
    return `恒速 · ${fmtBpm(t.bpm * scale)} BPM`
  }
  const segs = t.segments
  const chain = segs.slice(0, 4).map((s) => fmtBpm(s.bpm * scale)).join(' → ')
  const more = segs.length > 4 ? ` …(${segs.length} 段)` : ''
  const firstSwitch = segs[1] ? ` · ${formatClock(segs[1].start_seconds)} 切换` : ''
  return `${segs.length} 段变速 · ${chain}${more}${firstSwitch}`
})

/** 实时后果预览：按四档规则给出明确、诚实的反馈。 */
const tempoNotice = computed<{ tone: 'info' | 'warn' | 'err'; text: string } | null>(() => {
  const t = tempo.value
  if (!t) return null
  if (manualBpmInvalid.value) {
    return { tone: 'err', text: manualBpmInvalid.value }
  }
  if (tempoMode.value === 'constant') {
    const target = parsedManualBpm.value
    const base = t.bpm
    if (target === null || base === null || base <= 0) return null

    // 检查是否存在明显异速段（按累计拍偏移判定，覆盖 115→118 这类小幅长段变速与 180→200）
    let worstSeg: { start: number; end: number; bpm: number; drift: number } | null = null
    if (!t.constant && t.segments.length >= 2) {
      // 自动对齐倍速基准（例如原为 57.5→59，用户输 118 时按 2× 后的 115→118 计算偏移）
      const ratio = target / base
      const nearestMult = Math.abs(ratio - 2) <= 0.15 ? 2 : (Math.abs(ratio - 0.5) <= 0.08 ? 0.5 : 1)
      for (const seg of t.segments) {
        const refBpm = seg.bpm * nearestMult
        const span = Math.max(0, seg.end_seconds - seg.start_seconds)
        const drift = Math.abs(span * (target - refBpm) / 60)
        if (!worstSeg || drift > worstSeg.drift) {
          worstSeg = { start: seg.start_seconds, end: seg.end_seconds, bpm: refBpm, drift }
        }
      }
    }
    if (worstSeg && worstSeg.drift >= 0.5) {
      return {
        tone: 'warn',
        text: `${formatClock(worstSeg.start)}–${formatClock(worstSeg.end)} 原为 ${fmtBpm(worstSeg.bpm)} BPM，`
          + `全曲锁定 ${fmtBpm(target)} 会使该段偏离小节线约 ${worstSeg.drift.toFixed(1)} 拍（音频发声时间不变）。`,
      }
    }

    const ratio = target / base
    if (ratio >= 1.9 && ratio <= 2.1) {
      return {
        tone: 'info',
        text: `倍速记谱 (×2)：音符时值将拉长约 2 倍，与原曲音频保持同步。`,
      }
    }
    if (ratio >= 0.475 && ratio <= 0.525) {
      return {
        tone: 'info',
        text: `半速记谱 (÷2)：音符时值将缩短约一半，与原曲音频保持同步。`,
      }
    }
    const diffPct = Math.round(Math.abs(ratio - 1) * 100)
    if (diffPct > 15) {
      const sign = ratio > 1 ? '+' : '-'
      return {
        tone: 'warn',
        text: `与识别值 ${fmtBpm(base)} 相差 ${sign}${diffPct}%：音符时值将按比例重排以对齐原曲，请确认真实速度为 ${fmtBpm(target)} BPM。`,
      }
    }
    return {
      tone: 'info',
      text: `将合并为单条 ${fmtBpm(target)} BPM，并按原曲音频秒数重排音符。`,
    }
  }

  if (bpmScale.value !== 1) {
    const label = bpmScale.value === 2 ? '×2（音符时值拉长 2 倍）' : '÷2（音符时值缩短一半）'
    const keep = t.constant ? '' : '，保留原有变速结构'
    return {
      tone: 'info',
      text: `整体 ${label}${keep}，播放与原曲音频同步。`,
    }
  }
  if (tempoMode.value === 'segmented' && t.exact_points > t.segmented_points) {
    return {
      tone: 'info',
      text: `按段落合并速度点：由 ${t.exact_points} 个折叠为 ${t.segmented_points} 个，消除小节间微抖。`,
    }
  }
  return null
})

function toggle(key: string): void {
  checked.value = checked.value.includes(key)
    ? checked.value.filter((item) => item !== key)
    : [...checked.value, key]
}

function setMode(mode: TempoExportMode): void {
  tempoMode.value = mode
  if (mode === 'constant' && !manualBpmInput.value.trim()) {
    const base = tempo.value?.suggested_constant ?? tempo.value?.bpm
    if (base != null) manualBpmInput.value = fmtBpm(Math.round(base * bpmScale.value))
  }
}

function applyScale(scale: number): void {
  if (tempoMode.value === 'constant') {
    const current = parsedManualBpm.value ?? tempo.value?.bpm
    if (current != null && scale !== 1) {
      const factor = scale === 2 ? 2 : 0.5
      manualBpmInput.value = fmtBpm(Math.max(BPM_MIN, Math.min(BPM_MAX, current * factor)))
    }
    bpmScale.value = 1
    return
  }
  bpmScale.value = scale
}

function applySuggestedConstant(): void {
  const suggested = tempo.value?.suggested_constant
  if (suggested == null) return
  tempoMode.value = 'constant'
  bpmScale.value = 1
  manualBpmInput.value = fmtBpm(suggested)
}

function currentTempoPrefs() {
  return {
    tempo_mode: tempoMode.value,
    bpm_scale: tempoMode.value === 'constant' ? 1 : bpmScale.value,
    manual_bpm: tempoMode.value === 'constant' ? parsedManualBpm.value : null,
  }
}

function triggerDownload(url: string, filename: string): void {
  // 用隐藏的 <a> 触发：带 Content-Disposition，浏览器直接存盘、不跳页
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  document.body.appendChild(link)
  link.click()
  link.remove()
  emit('close')
}

function download(): void {
  if (!canDownload.value) return
  triggerDownload(
    svpUrl(props.jobId, selected.value.map((part) => part.key), currentTempoPrefs()),
    `${props.jobName || 'sheetsage2'}.svp`,
  )
}

function downloadMidi(): void {
  if (!canDownload.value) return
  triggerDownload(
    midiUrl(props.jobId, selected.value.map((part) => part.key), currentTempoPrefs()),
    `${props.jobName || 'sheetsage2'}.mid`,
  )
}
</script>

<template>
  <div class="modal-mask" @click.self="emit('close')">
    <div class="modal">
      <div class="modal-head">
        <b>下载 SVP 工程</b>
        <button class="modal-x" title="关闭" @click="emit('close')">×</button>
      </div>

      <p class="modal-sub">
        Synthesizer V Studio 工程，<b>带变速与歌词</b>，可直接打开。
        勾选要装进去的内容（默认只勾人声）。
      </p>

      <div v-if="loading" class="modal-loading">正在读取工程…</div>
      <div v-else-if="error" class="modal-error">{{ error }}</div>

      <template v-else-if="data">
        <label
          v-for="part in data.parts"
          :key="part.key"
          class="modal-row"
          :class="{ off: !part.available }"
        >
          <input
            type="checkbox"
            :checked="checked.includes(part.key)"
            :disabled="!part.available"
            @change="toggle(part.key)"
          />
          <span class="mr-main">
            <b>{{ part.label }}</b>
            <small v-if="!part.available">这个工程里没有</small>
            <small v-else>
              {{ part.notes }} 个音<template v-if="part.tracks > 1"> ·
                {{ part.tracks }} 轨</template>
              <template v-if="part.detail"> · {{ part.detail }}</template>
            </small>
          </span>
        </label>

        <!-- 速度导出设置 -->
        <div v-if="tempo" class="tempo-box">
          <div class="tempo-head">
            <b>速度设置</b>
            <span class="tempo-detected">{{ detectedSummary }}</span>
          </div>

          <div class="tempo-controls">
            <div class="seg-pills" role="radiogroup" aria-label="速度模式">
              <button
                type="button"
                class="pill"
                :class="{ on: tempoMode === 'auto' }"
                @click="setMode('auto')"
              >
                自动
              </button>
              <button
                v-if="showSegmentedOption"
                type="button"
                class="pill"
                :class="{ on: tempoMode === 'segmented' }"
                @click="setMode('segmented')"
              >
                按段规整 ({{ tempo.segmented_points }}点)
              </button>
              <button
                type="button"
                class="pill"
                :class="{ on: tempoMode === 'constant' }"
                @click="setMode('constant')"
              >
                锁定恒速
              </button>
            </div>

            <div class="scale-pills" role="group" aria-label="全局倍率">
              <button
                type="button"
                class="pill"
                :class="{ on: tempoMode !== 'constant' && bpmScale === 0.5 }"
                title="减半记谱（音符时值缩短一半，不破坏变速）"
                @click="applyScale(0.5)"
              >
                ÷2
              </button>
              <button
                v-if="tempoMode !== 'constant'"
                type="button"
                class="pill"
                :class="{ on: bpmScale === 1 }"
                @click="applyScale(1)"
              >
                1×
              </button>
              <button
                type="button"
                class="pill"
                :class="{
                  on: tempoMode !== 'constant' && bpmScale === 2,
                  hint: tempo.halftime_hint != null && bpmScale === 1 && tempoMode !== 'constant',
                }"
                :title="tempo.halftime_hint != null
                  ? `速度偏低，建议 ×2 变为约 ${fmtBpm(tempo.halftime_hint)} BPM`
                  : '翻倍记谱（音符时值拉长 2 倍，不破坏变速）'"
                @click="applyScale(2)"
              >
                ×2
              </button>
            </div>
          </div>

          <div v-if="tempoMode === 'constant'" class="tempo-input-row">
            <label class="tempo-label" for="manual-bpm-input">目标 BPM</label>
            <input
              id="manual-bpm-input"
              v-model="manualBpmInput"
              type="number"
              class="tempo-input"
              :min="BPM_MIN"
              :max="BPM_MAX"
              step="0.5"
              placeholder="例如 96"
            >
            <button
              v-if="tempo.suggested_constant != null && parsedManualBpm !== tempo.suggested_constant"
              type="button"
              class="pill"
              @click="applySuggestedConstant"
            >
              取整 {{ fmtBpm(tempo.suggested_constant) }}
            </button>
          </div>

          <div v-else-if="tempo.suggested_constant != null" class="tempo-suggest">
            <span>检测到近似恒速，可一键合并为单条速度：</span>
            <button type="button" class="link-btn" @click="applySuggestedConstant">
              锁定 {{ fmtBpm(tempo.suggested_constant) }} BPM
            </button>
          </div>

          <div v-if="tempoNotice" class="tempo-notice" :class="tempoNotice.tone">
            {{ tempoNotice.text }}
          </div>
        </div>

        <div class="modal-foot">
          <span class="modal-sum">
            选中 {{ totalNotes }} 个音 / {{ totalTracks }} 轨 · SVP {{ data.svp.version }}
          </span>
          <button class="btn-secondary" @click="emit('close')">取消</button>
          <button
            class="btn-secondary"
            :disabled="!canDownload"
            title="导出小节线对齐的 MIDI（含真实拍号、弱起小节与速度表）"
            @click="downloadMidi"
          >
            下载对齐 MIDI
          </button>
          <button class="btn-primary" :disabled="!canDownload" @click="download">
            下载 SVP
          </button>
        </div>
      </template>
    </div>
  </div>
</template>
