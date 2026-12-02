/**
 * 参数面板的纯逻辑单测（`npm test`）。
 *
 * 面板版式对齐 `静态页面.html`，但取值由后端 `/api/env` 给（`jobs.PARAM_SPECS`）：
 * 1. 工程没设过的参数用服务端默认值；
 * 2. 「语言」是下拉框（本项目比原型多的那一处），其余是标签按钮；
 * 3. 生成的补丁不改原对象（快照要能被 Vue 追踪到）；
 * 4. 4G 特供 / 阶段正在跑时面板只读。
 */
import { describe, expect, it } from 'vitest'
import {
  FALLBACK_PARAMS,
  optionPatch,
  paramLabel,
  paramRows,
  paramsLocked,
} from '../src/params'

describe('参数行', () => {
  it('扒谱只展示「范围」，精度/设备/量化由后端自动决策不展示', () => {
    const rows = paramRows(FALLBACK_PARAMS.transcribe, { range: '30' })
    expect(rows.map((row) => row.key)).toEqual(['range'])
    expect(rows[0]!.label).toBe('范围')
    expect(rows[0]!.value).toBe('30')
    expect(paramRows(FALLBACK_PARAMS.transcribe, undefined)[0]!.value).toBe('full')
  })

  it('没有 env（/api/env 没回来）时组件用 FALLBACK_PARAMS，函数本身不炸', () => {
    expect(paramRows(undefined, undefined)).toEqual([])
    expect(paramRows(FALLBACK_PARAMS.transcribe, undefined).length).toBe(1)
  })

  it('歌词识别只展示「段落」「语言」；模型/音源自动决策不展示', () => {
    const lyrics = paramRows(FALLBACK_PARAMS.lyrics, undefined)
    expect(lyrics.map((row) => row.label)).toEqual(['段落', '语言'])
    const language = lyrics.find((row) => row.key === 'language')!
    expect(language.widget).toBe('select')
    expect(language.options.map((item) => item.label)).toEqual([
      '自动', '中文', '英语', '日语', '粤语', '韩语',
      '西班牙语', '德语', '意大利语', '法语', '葡萄牙语', '俄语',
    ])
    expect(language.inline).toBeUndefined()
  })

  it('语言选韩语时，TIFA（默认）/ Qwen（可选）内联跟在语言下拉框后，不单独分行', () => {
    const lyrics = paramRows(FALLBACK_PARAMS.lyrics, { language: 'Korean' })
    expect(lyrics.map((row) => row.key)).toEqual(['skip_instrumental', 'language'])
    const language = lyrics.find((row) => row.key === 'language')!
    expect(language.inline?.key).toBe('ko_aligner')
    expect(language.inline?.value).toBe('tifa')
    expect(language.inline?.options.map((item) => item.label)).toEqual(['TIFA（默认）', 'Qwen（可选）'])

    const withQwen = paramRows(FALLBACK_PARAMS.lyrics, { language: 'Korean', ko_aligner: 'qwen' })
    expect(withQwen.find((row) => row.key === 'language')!.inline?.value).toBe('qwen')
  })

  it('歌词的「段落」默认只跑唱段（跳过前奏/间奏/尾奏），每个取值都带说明', () => {
    const row = paramRows(FALLBACK_PARAMS.lyrics, undefined)
      .find((item) => item.key === 'skip_instrumental')!
    expect(row.label).toBe('段落')
    expect(row.value).toBe('vocal')                // 没设过 -> 用默认值
    expect(row.options.map((item) => item.value)).toEqual(['vocal', 'all'])
    expect(row.options.map((item) => item.label)).toEqual(['只跑唱段', '全部段落'])
    for (const item of row.options) expect(item.hint).toBeTruthy()
    // 工程设过就跟着工程走
    expect(paramRows(FALLBACK_PARAMS.lyrics, { skip_instrumental: 'all' })
      .find((item) => item.key === 'skip_instrumental')!.value).toBe('all')
  })

  it('值 -> 显示名', () => {
    expect(paramLabel(FALLBACK_PARAMS.transcribe, 'range', '30')).toBe('前 30 秒')
    expect(paramLabel(FALLBACK_PARAMS.lyrics, 'language', '')).toBe('自动')
    expect(paramLabel(FALLBACK_PARAMS.transcribe, 'nope', 'x')).toBe('x')
  })
})

describe('参数补丁', () => {
  it('只改一项，不动原对象', () => {
    const before = { dtype: 'bf16', quantize: 'grid' }
    const after = optionPatch(before, 'quantize', 'off')
    expect(after).toEqual({ dtype: 'bf16', quantize: 'off' })
    expect(before.quantize).toBe('grid')         // 原对象没被改
    expect(after).not.toBe(before)
  })

  it('工程还没参数（老快照）时也能给出一份完整补丁', () => {
    expect(optionPatch(undefined, 'dtype', 'fp32')).toEqual({ dtype: 'fp32' })
  })
})

describe('面板只读的两种情况', () => {
  it('4G 特供：服务端锁定 -> 只读', () => {
    expect(paramsLocked(true, false)).toBe(true)
  })

  it('阶段正在跑 -> 只读（那一趟用的是改动前的值）', () => {
    expect(paramsLocked(false, true)).toBe(true)
  })

  it('默认模式且没在跑 -> 可改', () => {
    expect(paramsLocked(false, false)).toBe(false)
  })
})
