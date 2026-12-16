<script setup>
import { ref, reactive, computed, onMounted, onBeforeUnmount } from 'vue'
import * as api from './api'
import { exportBook } from './library'

const props = defineProps({ book: Object, personaId: [String, Number] })
const emit = defineEmits(['next', 'terms', 'remove'])

const loading = ref(true)
const err = ref('')
const note = ref('')
const seen = ref('')
const busy = ref('')

const llm = reactive({ current: null, items: [] })
const speech = reactive({ current: null, items: [] })
const speechOpts = computed(() => (speech.items || []).filter((s) => s && s.id !== 'auto'))
const plugins = ref([])
const keys = ref([])
const voice = reactive({ speed: 1.0, configId: 0, rate: 0.4 })
const asr = reactive({ available: false, engine: '' })
const pro = reactive({ items: [] })
const proEdit = reactive({})
const pet = reactive({ kind: '', player_ready: false, character: '' })

const draft = reactive({})

const llmFields = ['llm_api_key', 'llm_base_url', 'llm_model']
/* 每家语音服务自己的字段：切服务就换一组，不能把百炼的东西挂在自定义 TTS 下面 */
const SPEECH_FIELDS = {
  auto: ['dashscope_api_key', 'dashscope_tts_model', 'cosyvoice_voice_id'],
  'dashscope-qwen-tts': ['dashscope_api_key', 'dashscope_tts_model', 'cosyvoice_voice_id'],
  'dashscope-cosyvoice': ['dashscope_api_key', 'dashscope_tts_model', 'cosyvoice_voice_id'],
  'custom-tts': ['custom_tts_base_url', 'custom_tts_api_key', 'custom_tts_model', 'custom_tts_voice'],
}
/* 切服务时给「语音模型」铺一个对的默认值，避免一直挂着 qwen 的型号 */
const SPEECH_MODEL_DEFAULTS = {
  'dashscope-qwen-tts': 'qwen-audio-3.1-tts-flash',
  'dashscope-cosyvoice': 'cosyvoice-v2',
}
const curSpeechId = computed(() => speech.current?.current || 'auto')
const byField = (f) => keys.value.find((k) => k.field === f) || {}
const llmKeys = computed(() => llmFields.map((f) => ({ field: f, ...byField(f) })))
const speechFields = computed(() => SPEECH_FIELDS[curSpeechId.value] || SPEECH_FIELDS['dashscope-qwen-tts'])
const speechKeys = computed(() => speechFields.value.map((f) => ({ field: f, ...byField(f) })))
const isCustomSpeech = computed(() => curSpeechId.value === 'custom-tts')

const activeId = ref(0)
const activeName = ref('')
const pid = computed(() => activeId.value || Number(props.personaId) || pro.items[0]?.persona_id || 0)

function put(msg) { note.value = msg; setTimeout(() => { if (note.value === msg) note.value = '' }, 4000) }

async function load() {
  loading.value = true
  err.value = ''
  try {
    const [p, k, v, a, s, cv] = await Promise.all([
      api.providers(),
      api.providerKeys(),
      api.voiceRate().catch(() => ({ rate: 0.4 })),
      api.asrStatus().catch(() => ({ available: false, engine: '' })),
      api.proactiveStatus().catch(() => ({ items: [] })),
      api.currentVoice().catch(() => null),
    ])
    llm.current = p.llm.current
    llm.items = p.llm.items || []
    speech.current = p.speech.current
    speech.items = p.speech.items || []
    plugins.value = p.plugins?.items || []
    keys.value = k.items || []
    keys.value.forEach((it) => {
      if (!it.env.includes('KEY') && it.value && draft[it.field] === undefined) draft[it.field] = it.value
    })
    voice.rate = v.rate ?? 0.4
    if (cv?.profile) {
      voice.speed = Number(cv.profile.speed || 1.0)
      voice.configId = Number(cv.profile.voice_id || 0)
    }
    asr.available = !!a.available
    asr.engine = a.engine || ''
    pro.items = s.items || []
    try {
      const people = await api.listPersonas()
      const act = (people || []).find((p) => p && p.is_active)
      if (act) { activeId.value = act.id; activeName.value = act.name || '' }
    } catch { /* 没读到就按设置里的顺序回退 */ }
    pro.items.forEach((it) => {
      proEdit[it.persona_id] = {
        enabled: it.enabled,
        min_gap_min: it.min_gap_min,
        max_per_day: it.max_per_day,
        start: it.windows?.[0]?.start || '08:00',
        end: it.windows?.[0]?.end || '23:30',
      }
    })
    petStatus()
  } catch (e) {
    err.value = e.message || '读取设置失败'
  } finally {
    loading.value = false
  }
}

async function petStatus() {
  try {
    const r = await api.deskpetStatus(pid.value || undefined)
    pet.kind = r.kind || ''
    pet.player_ready = !!r.player_ready
    pet.character = r.character || ''
  } catch { /* 桌宠没起来时静默 */ }
}

async function saveKeys(fields) {
  const values = {}
  fields.forEach((f) => {
    const v = (draft[f] ?? '').trim()
    if (v) values[f] = v
  })
  if (!Object.keys(values).length) return put('没有改动，先填一个值。')
  busy.value = 'save-keys'
  try {
    const r = await api.saveProviderKeys(values)
    fields.forEach((f) => { delete draft[f] })
    put(r.changed ? `已保存（${r.changed} 项），下一轮生效。` : '已保存。')
    await load()
  } catch (e) {
    put(`保存失败：${e.message}`)
  } finally {
    busy.value = ''
  }
}

async function testAll() {
  busy.value = 'test'
  try {
    const r = await api.testProviderKeys()
    seen.value = r.ok
      ? `已连通 · ${r.mode || 'LLM'} · ${r.latency_ms}ms · 回声「${(r.reply || '').slice(0, 12)}」`
      : `未连通：${r.detail || r.message || '未知原因'}`
  } catch (e) {
    seen.value = `测试失败：${e.message}`
  } finally {
    busy.value = ''
  }
}

async function chooseLlm(e) {
  try {
    await api.pickLlm(e.target.value)
    put('已切换模型，下一轮对话生效。')
    await load()
  } catch (x) { put(`切换失败：${x.message}`) }
}

async function chooseSpeech(e) {
  const id = e.target.value
  try {
    const r = await api.pickSpeech(id)
    const next = SPEECH_MODEL_DEFAULTS[id]
    if (r?.clone_warning) {
      put(r.clone_warning)
      await load()
      return
    }
    if (next) {
      const cur = String(draft.dashscope_tts_model ?? byField('dashscope_tts_model').value ?? '').trim()
      const known = Object.values(SPEECH_MODEL_DEFAULTS)
      if (!cur || known.includes(cur)) draft.dashscope_tts_model = next
      put(`已切换语音服务，语音模型改为 ${next}，点「保存语音配置」写入。`)
    } else {
      put('已切换语音服务。')
    }
    await load()
  } catch (x) { put(`切换失败：${x.message}`) }
}

async function saveRate() {
  if (!voice.configId) return put('还没有可写入的音色配置。')
  try {
    await api.updateVoiceConfig(voice.configId, { speed: Number(voice.speed) })
    put(`语速已保存为 ${Number(voice.speed).toFixed(2)}×。`)
    await load()
  } catch (x) { put(`保存失败：${x.message}`) }
}

async function flip(fn, label) {
  try { await fn() } finally { put(label) ; await load() }
}

/* 插件自检：直接把结论显示在卡片里，而不是「结果见日志」。 */
const mod = ref(null), modBusy = ref(false), modErr = ref(''), modGuide = ref(false)
async function runSelfcheck() {
  modBusy.value = true; modErr.value = ''
  try {
    mod.value = await api.selfcheckPlugins()
    mod.value.at = new Date()
  } catch (e) {
    modErr.value = e.message; mod.value = null
  } finally { modBusy.value = false }
}

function hookCount(h) {
  if (!h) return 0
  if (Array.isArray(h)) return h.length
  return Object.keys(h).length
}

/* 把宿主自检的内部术语翻成人话：前 4 项是对「宿主契约」的验证（固定结论），
   只有最后一项反映用户实际装的插件状态。测试值 out='hi!' 等不外露。 */
const CHECK_LABELS = {
  '钩子签名 (value, ctx)': '插件接口签名正确（接收 value 与 ctx 两个参数）',
  '返回值被采用': '插件的返回值会被宿主采用',
  '异常被隔离': '插件报错不会影响对话，只记录不中断',
  '超时被放弃': '超时的插件会被跳过，不会拖慢回复',
}
function checkLabel(c) { return CHECK_LABELS[c.check] || c.check }
function checkDetail(c) {
  if (c.ok || !c.detail) return ''
  // 已安装插件的告警保留原文（对用户有用）；内部合成测试的细节隐藏
  if (c.check.startsWith('已安装 MOD')) return c.detail
  return '宿主内部自检未通过，请重新加载后再试'
}

async function doExport() {
  try {
    if (!props.book) throw new Error('藏书数据未就绪，请稍后重试')
    const r = await exportBook(props.book)
    put(r.server
      ? `已导出：人物 ${r.counts?.personas ?? 0} · 事实 ${r.counts?.facts ?? 0} · 消息 ${r.counts?.messages ?? 0} · 记忆 ${r.counts?.memories ?? 0}`
      : '已导出本机书页（后端没连上，账号数据未包含）。')
  } catch (e) { put(`导出失败：${e.message}`) }
}

function onPluginsToggle(e) {
  if (e?.target?.open && !mod.value && !modBusy.value) runSelfcheck()
}

async function pickMod(e) {
  const file = e.target?.files?.[0]
  e.target.value = ''
  if (!file) return
  modBusy.value = true; modErr.value = ''
  try {
    const r = await api.installPlugin(file)
    put(`已收录「${r.plugin?.name || r.id || file.name}」，正在重新加载…`)
    await api.reloadPlugins()
    await load()
    modGuide.value = false
    await runSelfcheck()
  } catch (x) {
    modErr.value = x.message || '上传失败'
  } finally { modBusy.value = false }
}

async function toggle(p, on) {
  try {
    await api.togglePlugin(p.id, on)
    await load()
    put(`${p.name || p.id} 已${on ? '开启' : '关闭'}。`)
  } catch (e) {
    put(`切换失败：${e.message}`)
  }
}

async function uninstallMod(p) {
  if (!window.confirm(`确定卸载「${p.name || p.id}」吗？\n将删除插件文件与备份，不可恢复。`)) return
  modBusy.value = true
  try {
    const r = await api.uninstallPlugin(p.id)
    await load()
    if (mod.value) await runSelfcheck()
    put(`已卸载「${p.name || p.id}」，重新加载完成（剩余 ${r.remaining} 个插件）。`)
  } catch (e) {
    put(`卸载失败：${e.message}`)
  } finally { modBusy.value = false }
}

async function savePro(id) {
  const c = proEdit[id]
  try {
    await api.saveProactiveConfig({
      persona_id: id,
      enabled: !!c.enabled,
      windows: [{ start: c.start, end: c.end }],
      min_gap_min: Number(c.min_gap_min) || 90,
      max_per_day: Number(c.max_per_day) || 4,
      channels: { text: true, voice: false },
    })
    await load()
    put('主动陪伴已保存。')
  } catch (e) {
    put(`保存失败：${e.message}`)
  }
}

async function scanChars() {
  busy.value = 'scan'
  try {
    const r = await api.scanCharacters()
    await petStatus()
    put(`已扫描：${r.count ?? r.total ?? 0} 个角色包。`)
  } catch (e) {
    put(`扫描失败：${e.message}`)
  } finally {
    busy.value = ''
  }
}

/* 声音克隆：上传 → 切段 → 选参考 → 试听 → 存成音色 */
const cloneFile = ref(null)
const cloneBusy = ref(false)
const cloneState = ref('')
const cloneJobId = ref('')
const cloneJobData = ref(null)
const clonePick = ref(1)
const cloneName = ref('')
const previewUrl = ref('')

/* 语音合成卡片：实时显示「实际」调用的引擎（不是下拉框里选的那个） */
const engStatus = ref(null)
let engTimer = 0
const engLabel = computed(() => {
  const e = engStatus.value?.engine
  if (e === 'custom') return '自定义 · 硅基流动 CosyVoice2'
  if (e === 'dashscope' || e === 'cloud') return '百炼 · Qwen-Audio-TTS'
  if (e === 'vits') return '本地预置音色'
  return '还没有合成过'
})
const engDown = computed(() => {
  const s = Math.max(0, Math.round(engStatus.value?.custom_down_seconds || 0))
  return s ? `${Math.floor(s / 60)} 分 ${s % 60} 秒` : ''
})
/* 降级提示：克隆音色走不了时明确告诉用户「这不是 ta 的声音」，别让人误以为还是本人。 */
const engFallback = computed(() => {
  const f = engStatus.value?.fallback || ''
  if (f === 'dashscope' || f === 'custom-failed') return '克隆音色暂时不可用，已临时改用云端预置音色（不是 ta 的原声）'
  if (f === 'custom-cooldown') return '自定义语音冷却中，临时改用云端预置音色（不是 ta 的原声）'
  return ''
})
const engAgo = computed(() => {
  const at = engStatus.value?.at || 0
  if (!at) return ''
  const s = Math.max(0, Math.round(Date.now() / 1000 - at))
  return s < 5 ? '刚刚' : s < 60 ? `${s} 秒前` : `${Math.floor(s / 60)} 分钟前`
})
async function loadEngineStatus() {
  try { engStatus.value = await api.ttsEngineStatus() } catch { /* 忽略：状态行不影响设置 */ }
}
const transcripts = computed(() => (cloneJobData.value?.analysis?.transcripts) || [])

function pickFile(e) {
  cloneFile.value = e.target.files?.[0] || null
  cloneState.value = cloneFile.value ? `已选 ${cloneFile.value.name}` : ''
  previewUrl.value = ''
}

async function pollClone(jobId) {
  for (let i = 0; i < 120; i++) {
    const j = await api.cloneJob(jobId)
    cloneJobData.value = j
    if (j.status === 'done') { cloneState.value = `切出 ${(j.analysis?.transcripts || []).length} 段，挑一段当参考。`; return j }
    if (j.status === 'failed') { cloneState.value = `分析失败：${j.error || '未知原因'}`; return j }
    cloneState.value = `正在分析（${j.progress || 0}%）…`
    await new Promise((r) => setTimeout(r, 1500))
  }
  cloneState.value = '分析超时，稍后在克隆任务里看。'
}

async function startClone() {
  if (!cloneFile.value) return
  cloneBusy.value = true
  try {
    const r = await api.cloneUpload(cloneFile.value, props.personaId || undefined)
    cloneJobId.value = r.job_id || r.id
    if (!cloneJobId.value) throw new Error('后端没回任务号')
    cloneState.value = '已上传，开始分析…'
    await pollClone(cloneJobId.value)
  } catch (e) {
    cloneState.value = `上传失败：${e.message}`
  } finally {
    cloneBusy.value = false
  }
}

async function useSegment() {
  try {
    await api.cloneReference(cloneJobId.value, { index: clonePick.value })
    const t = transcripts.value[clonePick.value - 1] || {}
    cloneState.value = `参考已选定：${(t.text || '').slice(0, 24) || '第 ' + clonePick.value + ' 段'}`
    if (!cloneName.value) cloneName.value = `${activeName.value || '我的'} 音色`.trim()
  } catch (e) { cloneState.value = `选段失败：${e.message}` }
}

async function previewClone() {
  try {
    cloneState.value = '正在合成试听…'
    const r = await api.clonePreview(cloneJobId.value)
    previewUrl.value = api.cloneFileUrl(cloneJobId.value, r.file || 'preview.wav')
    cloneState.value = `试听已生成${r.similarity ? `，相似度 ${(r.similarity * 100).toFixed(0)}%` : ''}。`
  } catch (e) { cloneState.value = `试听失败：${e.message}` }
}

async function saveClone() {
  try {
    await api.cloneSave(cloneJobId.value, {
      name: cloneName.value.trim() || `${activeName.value || '我'} 的音色`,
      gender: 'female', persona_id: props.personaId || undefined, activate: true,
    })
    cloneState.value = '已存成音色，并设为当前声音。'
    await load()
  } catch (e) { cloneState.value = `保存失败：${e.message}` }
}

/* ---------- 分发 / 模型管理（路线C） ---------- */
const setup = reactive({ core_ready: null, models: {}, gpu: {} })
const setupBusy = ref(false)

async function loadSetup() {
  try {
    Object.assign(setup, await api.setupStatus())
  } catch (e) {
    // 开发态没有 setup 接口也不影响其它功能
  }
}
async function downloadModels(tier) {
  if (!window.confirm(`下载${tier === 'core' ? '核心模型（约 4.8GB）' : '全套模型（约 6GB）'}？\n请保持网络畅通，可断点续传。`)) return
  setupBusy.value = true
  try {
    const r = await api.setupDownload(tier)
    put(`已开始下载${tier === 'core' ? '核心' : '全套'}模型，后台进行中。`)
    setTimeout(loadSetup, 3000)
  } catch (e) {
    put(`启动下载失败：${e.message}`)
  } finally { setupBusy.value = false }
}

onMounted(load)
onMounted(loadSetup)
onMounted(() => { loadEngineStatus(); engTimer = setInterval(loadEngineStatus, 3000) })
onBeforeUnmount(() => { clearInterval(engTimer) })
</script>

<template>
  <p class="small">配置保存在本机。密钥只存在后端，这里只显示尾号。</p>
  <p v-if="err" class="notice">读取失败：{{ err }}。后端没起来的话，先去看一眼控制台。</p>

  <details open>
    <summary>语言模型</summary>
    <div class="row">
      <span class="note">{{ llm.current?.label || '未选择' }} · {{ llm.current?.ready ? '已就绪' : '未配置 Key' }}</span>
      <span class="note">{{ llm.current?.mode === 'live' ? '真实调用' : '演示模式' }}</span>
    </div>
    <label>模型
      <select :value="llm.current?.current || ''" @change="chooseLlm">
        <option v-for="m in llm.items" :key="m.id" :value="m.id">{{ m.label }} · {{ m.vendor }}</option>
      </select>
    </label>
    <label v-for="k in llmKeys" :key="k.field">{{ k.label || k.field }}
      <input v-model="draft[k.field]" type="text" autocomplete="off"
             :placeholder="k.configured ? (k.env.includes('KEY') ? `已保存 · 尾号 ${k.tail}` : (k.hint || '已保存')) : (k.hint || '未配置')">
    </label>
    <div class="actions">
      <button class="secondary" :disabled="busy === 'test'" @click="testAll">{{ busy === 'test' ? '测试中…' : '测试连接' }}</button>
      <button class="primary" :disabled="busy === 'save-keys'" @click="saveKeys(llmFields)">保存并启用</button>
    </div>
    <p v-if="seen" class="note">{{ seen }}</p>
  </details>

  <details>
    <summary>语音合成</summary>
    <div class="row">
      <span class="note">{{ speech.current?.label || '未选择' }}<template v-if="speech.current?.status || speech.current?.state"> · {{ speech.current.status || speech.current.state }}</template></span>
    </div>
    <p class="note engline">
      实际调用：<b>{{ engLabel }}</b>
      <template v-if="engStatus?.engine"> · {{ engStatus.voice ? engStatus.voice.slice(0, 18) : '默认音色' }}</template>
      <template v-if="engDown"> · 自定义语音冷却中，剩 {{ engDown }}（期间自动走百炼）</template>
      <template v-if="engAgo"> · {{ engAgo }}</template>
    </p>
    <p v-if="engFallback" class="note warn">{{ engFallback }}。恢复后会自动切回克隆音色。</p>
    <label>语音服务
      <select :value="speech.current?.current || ''" @change="chooseSpeech">
        <option v-for="s in speechOpts" :key="s.id" :value="s.id">{{ s.label || s.id }}</option>
      </select>
    </label>
    <label v-for="k in speechKeys" :key="k.field">{{ k.label || k.field }}
      <input v-model="draft[k.field]" type="text" autocomplete="off"
             :placeholder="k.configured ? (k.env.includes('KEY') ? `已保存 · 尾号 ${k.tail}` : (k.hint || '已保存')) : (k.hint || '未配置')">
    </label>
    <p v-if="isCustomSpeech" class="note">自定义 TTS 走 OpenAI 兼容接口：地址填到 /v1，系统自己拼 /audio/speech；这里用的是对方平台的音色名，不是复刻音色。</p>
    <label>语速 ×{{ Number(voice.speed).toFixed(2) }}
      <input v-model.number="voice.speed" type="range" min="0.5" max="2" step="0.05">
    </label>
    <p class="note">1.00× 是正常人语速；要快往右拉，要慢往左拉。存进当前音色配置，只影响这一位人物的声音。</p>
    <div class="actions">
      <button class="secondary" @click="saveRate">保存语速</button>
      <button class="primary" @click="saveKeys(speechFields)">保存语音配置</button>
    </div>
  </details>

  <details>
    <summary>声音克隆</summary>
    <p class="note">已移到第三章「拾取故人」——每位人物各自一条声音，录完直接绑在 ta 身上，这里不再单独设置。</p>
  </details>

  <details>
    <summary>语音识别</summary>
    <p class="note">{{ asr.available ? `已就绪 · ${asr.engine}` : `未就绪 · ${asr.engine || '未配置引擎'}` }}（识别在通话与录音上传时使用）</p>
  </details>

  <details @toggle="onPluginsToggle">
    <summary>插件（MOD）</summary>
    <p class="note small">插件是本地扩展：一个 zip 包，根目录放 <code>plugin.py</code> 与 <code>manifest.json</code>。宿主在对话的五个环节调用插件钩子，可清洗输入、改写输出。装好后在这里启用或停用。</p>

    <p class="note small warn">插件在本机进程内运行，不经过沙箱隔离，可读取对话上下文并改写输出。请只安装来源可信、你已审阅过代码的插件。</p>

    <div class="modstate" :class="{ bad: mod && !mod.ok, idle: !mod && !modErr }">
      <b v-if="modBusy">正在检查插件接口…</b>
      <b v-else-if="modErr">插件接口检查失败：{{ modErr }}</b>
      <b v-else-if="!mod">点「检查接口」查看插件运行状态。</b>
      <template v-else>
        <b>{{ mod.ok ? '插件接口正常' : '插件接口有异常' }}</b>
        <span class="note"> · 协议 v{{ mod.api_version }} · 可用钩子 {{ hookCount(mod.hooks) }} 个 · 单插件超时 {{ mod.timeout }}s / 累计预算 {{ mod.budget }}s</span>
        <ul class="checks">
          <li v-for="c in mod.checks" :key="c.check" :class="{ fail: !c.ok }">
            {{ c.ok ? '✓' : '✕' }} {{ checkLabel(c) }}<span v-if="checkDetail(c)" class="note"> — {{ checkDetail(c) }}</span>
          </li>
        </ul>
        <p class="note">前四项是宿主用临时插件做的接口自检（返回值生效、异常隔离、超时跳过等），不代表你装的插件行为。</p>
      </template>
    </div>

    <div class="modrow" v-for="p in plugins" :key="p.id">
      <span>
        <b>{{ p.name || p.id }}</b>
        <span class="note"> — {{ p.description || '无描述' }}<template v-if="p.version"> · v{{ p.version }}</template></span>
        <span v-if="p.error" class="note err"> · 异常：{{ p.error }}</span>
        <span v-if="p.warnings?.length" class="note warn"> · 提醒：{{ p.warnings.join('；') }}</span>
      </span>
      <span class="modops">
        <input type="checkbox" :checked="!!p.enabled" @change="toggle(p, $event.target.checked)" :aria-label="`启用 ${p.name || p.id}`">
        <button class="mod-uninstall" :disabled="modBusy" @click="uninstallMod(p)" :title="`卸载 ${p.name || p.id}`">卸载</button>
      </span>
    </div>
    <p v-if="!plugins.length" class="note">还没有装插件。</p>

    <details class="hooklist">
      <summary class="note">可用钩子（点开查看）</summary>
      <ul class="note small">
        <li><code>on_user_message</code> — 用户消息入库前（可清洗、可拦截）</li>
        <li><code>on_prompt</code> — 提示词组装完成后（value 是 system 文本）</li>
        <li><code>on_reply</code> — 模型回复生成后、落库前（value 是回复文本）</li>
        <li><code>on_memory_write</code> — 抽取到新记忆后（value 是记忆文本）</li>
        <li><code>on_tts</code> — 决定语音参数时（value 是 voice 参数字典）</li>
      </ul>
      <p class="note small">钩子函数统一签名 <code>(value, ctx)</code>，返回 <code>None</code> 表示不修改；<code>ctx</code> 里保证有 <code>hook / host / persona / user_id / history</code>。</p>
    </details>

    <div class="actions">
      <button class="secondary" :disabled="modBusy" @click="runSelfcheck">检查接口</button>
      <button class="secondary" :disabled="modBusy" @click="modGuide=!modGuide">{{ modGuide ? '收起上传' : '上传 MOD' }}</button>
      <button class="secondary" :disabled="modBusy" @click="flip(api.reloadPlugins, '已重新加载插件。')">重新加载</button>
    </div>

    <div v-if="modGuide" class="modguide">
      <ol>
        <li>准备一个 zip，根目录包含两个文件：<code>plugin.py</code>（必需）和 <code>manifest.json</code>（必需，声明 id / name / version）。</li>
        <li><code>plugin.py</code> 里只写钩子函数，例如
          <code>def on_reply(value, ctx): return value</code>。未按 <code>manifest.json</code> 声明也没关系，宿主以实际实现的钩子为准。</li>
        <li>选好文件点「选择 MOD 压缩包」上传，系统会解包、扫描、然后自动跑一次接口检查；同名插件会先备份成 <code>.bak-时间戳</code> 再覆盖。</li>
      </ol>
      <p class="note small">manifest 示例：
        <code>{"id":"my-mod","name":"我的插件","version":"1.0.0","api":1,"hooks":["on_reply"],"description":"说明"}</code></p>
      <label class="filepick">
        <input type="file" accept=".zip" :disabled="modBusy" @change="pickMod">
        <span>{{ modBusy ? '正在上传并检查…' : '选择 MOD 压缩包' }}</span>
      </label>
    </div>
  </details>

  <details>
    <summary>模型管理（首次启动下载）</summary>
    <p class="note small">安装包不含 AI 模型（体积太大）。第一次使用需下载核心模型约 4.8GB；脚本会自动检测显卡并推荐匹配版 torch，无独立显卡则用 CPU 版。下载支持断点续传。</p>
    <div class="modstate" :class="{ bad: setup.core_ready === false, idle: setup.core_ready === null }">
      <b>{{ setup.core_ready === null ? '正在检查模型…' : (setup.core_ready ? '核心模型已就绪' : '核心模型缺失，请先下载') }}</b>
      <span v-if="setup.gpu?.has_nvidia" class="note"> · 检测到 NVIDIA 显卡，建议 torch {{ setup.gpu.torch_recommend || 'GPU 版' }}</span>
      <span v-else class="note"> · 未检测到独立显卡，使用 CPU 版</span>
    </div>
    <ul class="checks">
      <li v-for="(m, k) in setup.models" :key="k" :class="{ fail: !m.installed }">
        {{ m.installed ? '✓' : '✕' }} {{ k }}<span class="note"> — {{ m.size_mb }}MB{{ m.core ? '（核心）' : '（可选）' }}</span>
      </li>
    </ul>
    <div class="actions">
      <button class="secondary" :disabled="setupBusy || setup.core_ready === null" @click="downloadModels('core')">下载核心模型</button>
      <button class="secondary" :disabled="setupBusy || setup.core_ready === null" @click="downloadModels('full')">下载全套（含语音）</button>
      <button class="secondary" :disabled="setupBusy" @click="loadSetup">刷新状态</button>
    </div>
  </details>

  <details>
    <summary>主动陪伴</summary>
    <p v-if="!pro.items.length" class="note">还没有可配置的人格。</p>
    <div v-for="it in pro.items" :key="it.persona_id" class="block">
      <div class="row">
        <b>人格 #{{ it.persona_id }}</b>
        <span class="note">今天已发 {{ it.sent_today }} 条</span>
      </div>
      <label class="inline"><input v-model="proEdit[it.persona_id].enabled" type="checkbox"> 允许 ta 主动找你</label>
      <label>时段
        <span class="pair">
          <input v-model="proEdit[it.persona_id].start" type="time">
          <input v-model="proEdit[it.persona_id].end" type="time">
        </span>
      </label>
      <label>最少间隔（分钟）<input v-model.number="proEdit[it.persona_id].min_gap_min" type="number" min="5" max="1440" step="5"></label>
      <label>每天最多<input v-model.number="proEdit[it.persona_id].max_per_day" type="number" min="1" max="20"></label>
      <div class="actions"><button class="primary" @click="savePro(it.persona_id)">保存</button></div>
    </div>
  </details>

  <details>
    <summary>藏书管理与授权</summary>
    <div class="actions">
      <button class="secondary" @click="doExport">导出数据 / 备份</button>
      <button class="secondary" @click="emit('terms')">AI 标识与同意书</button>
    </div>
  </details>

  <p v-if="note" class="notice">{{ note }}</p>
  <div class="actions">
    <button class="primary" @click="emit('next')">继续 · 写人物 →</button>
  </div>
</template>

<style scoped>
.row { display: flex; align-items: baseline; justify-content: space-between; gap: .6rem; }
.block { padding: .5rem 0 .2rem; border-bottom: 1px dotted var(--line); }
.block:last-child { border-bottom: 0; }
.inline { display: flex; align-items: center; gap: .45rem; }
.pair { display: flex; gap: .4rem; }
.pair input { width: auto; flex: 1; }
label > input[type="range"] { width: 100%; }

/* MOD 自检状态与上传引导 */
.note.warn { color:#9a5f34; }
.note.err { color:#a4503f; }
.hooklist { margin:.4rem 0; }
.hooklist > summary { cursor:pointer; }
.hooklist ul { margin:.3rem 0; padding-left:1.2rem; }
.modstate { margin:.45rem 0 .6rem; padding:.55rem .7rem; border:1px solid var(--line); border-radius:6px; background:rgba(255,255,255,.35); }
.modstate b { font-family:var(--serif); font-size:.95rem; }
.modstate.bad { border-color:#b46a5e; background:rgba(180,106,94,.07); }
.modstate.bad b { color:#a4503f; }
.modstate.idle { color:#6b6250; }
.checks { margin:.35rem 0 0; padding-left:0; list-style:none; font-size:.82rem; line-height:1.6; }
.checks li { color:#4c614f; }
.checks li.fail { color:#a4503f; }
.modrow { display:flex; align-items:center; justify-content:space-between; gap:.6rem; padding:.35rem 0; border-bottom:1px dotted var(--line); }
.modops { display:inline-flex; align-items:center; gap:.5rem; flex:0 0 auto; }
.mod-uninstall { border:1px solid var(--line); background:transparent; color:#a4503f; border-radius:4px; padding:.1rem .4rem; font-size:.72rem; cursor:pointer; }
.mod-uninstall:hover:not(:disabled) { background:rgba(164,80,63,.08); }
.mod-uninstall:disabled { opacity:.5; cursor:not-allowed; }
.modguide { margin-top:.6rem; padding:.6rem .75rem; border:1px dashed var(--line); border-radius:6px; font-size:.85rem; line-height:1.7; }
.modguide ol { margin:.2rem 0 .6rem; padding-left:1.15rem; }
.modguide code { font-family:var(--mono, ui-monospace, monospace); font-size:.8rem; background:rgba(0,0,0,.05); padding:0 .2rem; border-radius:3px; }
.filepick { display:inline-flex; align-items:center; gap:.4rem; }
.filepick input[type="file"] { max-width:16rem; }
</style>
