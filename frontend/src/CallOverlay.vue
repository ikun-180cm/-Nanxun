<template>
  <div class="veil call-veil" @click.self="$emit('close')">
    <section class="call">
      <header class="top">
        <p class="kicker">LIVE / 千里传音</p>
        <h2>{{ whoName }}</h2>
        <WarmupGate compact @ready="warmReady=true" />
        <p class="note" v-if="state==='idle'">直接说话就行，说完停一下，{{ta}}会接。</p>
        <p class="note" v-else-if="state==='rec'">正在听…</p>
        <p class="note" v-else-if="state==='wait'">{{ta}}在听，也在想…</p>
        <p class="note" v-else>通话结束</p>
        <button class="shut" @click="$emit('close')">挂断 ×</button>
      </header>

      <ol class="lines" ref="box">
        <li v-for="(l,i) in rows" :key="i" :class="l.who">
          <span class="who">{{ l.who==='me' ? '我' : whoName }}</span>
          <p class="say">{{ l.text }}</p>
        </li>
        <li v-if="!rows.length" class="hint">还没开口。直接说话，{{whoName}}就在听；也可以先在右栏打字。</li>
      </ol>

      <div class="dock">
        <div class="mic">
          <button class="ring" :disabled="!micReady || !warmReady || state==='wait'" @click="toggleRec">
            <span class="glyph">{{ state==='rec' ? '■' : '●' }}</span>
            <span class="cap">{{ state==='rec' ? '说完了' : '说话' }}</span>
          </button>
          <p class="tiny" v-if="!asrReady">这台机器上的语音识别还没装（sensevoice），先用下面打字。</p>
          <p class="tiny" v-else-if="!person?.id">先选一个人格。</p>
        </div>

        <form class="type" @submit.prevent="say">
          <input v-model="text" :placeholder="warmReady ? '有什么想说的…' : '服务预热中，请稍候…'" :disabled="!warmReady || state==='wait'" />
          <button class="primary" type="submit" :disabled="!warmReady || !text.trim() || state==='wait'">说</button>
        </form>
      </div>

      <p class="notice" v-if="err">{{ err }}</p>
      <p class="foot">计时 {{ clock }} · {{ bubbles }} 句。语音合成沿用第二章里选的音色。</p>
    </section>
  </div>
</template>

<script setup>
import { computed, onMounted, onBeforeUnmount, ref, nextTick } from 'vue'
import * as api from './api.js'
import { speak, hush } from './petBus.js'
import { pronoun, who } from './pronoun.js'
import WarmupGate from './WarmupGate.vue'

const props = defineProps({ person: Object, conversationId: [Number, String, null] })
const emit = defineEmits(['close', 'notice'])
const ta = computed(() => pronoun(props.person))
const whoName = computed(() => who(props.person))

const rows = ref([])
const text = ref('')
const err = ref('')
const state = ref('idle') // idle | rec | wait
const asrReady = ref(true)
const warmReady = ref(false)   // 冷启动预热未完成前禁用说话/打字
const box = ref(null)
const startedAt = ref(Date.now())
const now = ref(Date.now())
let tick = null
let media = null
let chunks = []
let player = null
let closed = false
/* 整轮通话只开一次麦克风、只建一个 AudioContext：
 * 之前每说完一句就 stop 掉轨道、close 掉 context，下一轮再重新 getUserMedia，
 * 等于每轮都把系统音频设备重开一次，界面会跟着闪一下。 */
let callStream = null
let ac = null, vadSrc = null, vadAn = null, vadBuf = null

const micReady = computed(() => asrReady.value && !!props.person?.id)
const bubbles = computed(() => rows.value.filter((r) => r.who === 'her').length)
const clock = computed(() => {
  const s = Math.max(0, Math.floor((now.value - startedAt.value) / 1000))
  return `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`
})

function push(who, s) {
  if (!s) return
  rows.value.push({ who, text: s })
  nextTick(() => { if (box.value) box.value.scrollTop = box.value.scrollHeight })
}

onMounted(async () => {
  tick = setInterval(() => (now.value = Date.now()), 1000)
  try {
    const s = await api.asrStatus()
    asrReady.value = !!s?.available
  } catch { asrReady.value = false }
  /* 免按键：预热完成后自动开始听，不用先点「说话」。
     冷启动时若预热还没好，等 warmReady 变 true 再开，避免第一句撞上未就绪的 LLM/TTS。 */
  const tryAutoStart = () => {
    if (closed || state.value !== 'idle' || !micReady.value || !warmReady.value) return false
    toggleRec()
    return true
  }
  if (!tryAutoStart()) {
    const unwatch = setInterval(() => { if (tryAutoStart()) clearInterval(unwatch) }, 500)
    setTimeout(() => clearInterval(unwatch), 105000)  // 和预热超时兜底对齐
  }
})

onBeforeUnmount(() => {
  closed = true
  clearInterval(tick)
  stopVad()
  try { callStream?.getTracks().forEach((t) => t.stop()) } catch {}
  try { ac?.close() } catch {}
  callStream = null; ac = null; vadSrc = null; vadAn = null
  try { player?.pause() } catch {}
  hush(true)
})

async function toggleRec() {
  if (state.value === 'rec') return stopRec()
  err.value = ''
  try {
    const stream = await ensureStream()
    chunks = []
    media = new MediaRecorder(stream, { mimeType: pickMime() })
    media.ondataavailable = (e) => { if (e.data?.size) chunks.push(e.data) }
    media.onstop = () => {
      sendVoice(new Blob(chunks, { type: media.mimeType || 'audio/webm' }))
    }
    media.start()
    state.value = 'rec'
    startVad(stream)
  } catch (e) {
    asrReady.value = false
    err.value = `拿不到麦克风：${e.message}`
    state.value = 'idle'
  }
}

/** 整轮通话复用同一条麦克风流，别每轮重开设备（重开时系统会把录音设备过一遍）。 */
async function ensureStream() {
  const live = callStream && callStream.getAudioTracks().some((t) => t.readyState === 'live')
  if (!live) {
    callStream = await navigator.mediaDevices.getUserMedia({ audio: true })
    vadSrc = null // 换了新流，分析节点要重建
  }
  return callStream
}

/* 免按键的核心：听到人声后，静音 1.1 秒就自动结束这一段；一直没人说话 15 秒也收口。 */
let vadTimer = null, speechSeen = false, quietMs = 0, listenedMs = 0
function startVad(stream) {
  stopVad()
  speechSeen = false; quietMs = 0; listenedMs = 0
  try {
    if (!ac) ac = new (window.AudioContext || window.webkitAudioContext)()
    if (ac.state === 'suspended') ac.resume().catch(() => {})
    if (!vadSrc) {
      vadSrc = ac.createMediaStreamSource(stream)
      vadAn = ac.createAnalyser()
      vadAn.fftSize = 1024
      vadSrc.connect(vadAn)
      vadBuf = new Float32Array(vadAn.fftSize)
    }
    vadTimer = setInterval(() => {
      if (state.value !== 'rec') return stopVad()
      listenedMs += 120
      vadAn.getFloatTimeDomainData(vadBuf)
      let sum = 0
      for (let i = 0; i < vadBuf.length; i++) sum += vadBuf[i] * vadBuf[i]
      const rms = Math.sqrt(sum / vadBuf.length)
      if (rms > 0.018) { speechSeen = true; quietMs = 0 } else { quietMs += 120 }
      if (speechSeen && quietMs >= 1100) stopRec()
      else if (!speechSeen && listenedMs >= 15000) stopRec()
    }, 120)
  } catch { /* 分析器不可用就退回手动 */ }
}
function stopVad() {
  clearInterval(vadTimer); vadTimer = null
  // AudioContext 和麦克风都留着给下一轮用，关掉再建会让设备重开一次。
}

function pickMime() {
  const list = ['audio/webm;codecs=opus', 'audio/webm', 'audio/ogg;codecs=opus']
  return list.find((m) => window.MediaRecorder?.isTypeSupported?.(m)) || ''
}

function stopRec() {
  stopVad()
  try { media?.stop() } catch {}
  state.value = 'wait'
}

/** 后端给的 base64 wav → 可播放的 blob URL */
function blobUrlFromBase64(data) {
  try {
    const blob = new Blob([Uint8Array.from(atob(data), (c) => c.charCodeAt(0))], { type: 'audio/wav' })
    return URL.createObjectURL(blob)
  } catch { return '' }
}

/** 先把音频元素建好并预载，轮到它时直接 play，避免两句之间等解码 */
function makeAudio(src) {
  const a = new Audio(src)
  a.preload = 'auto'
  try { a.load() } catch {}
  return a
}

function playAudio(a) {
  return new Promise((resolve) => {
    if (!a || typeof a.play !== 'function') return resolve()
    let settled = false
    let started = false
    const done = () => {
      if (settled) return
      settled = true
      resolve()
    }
    const go = () => {
      // 只允许开播一次：canplaythrough 和兜底定时器会先后到，
      // 之前没拦，第二次 play() 会把正在播的一句从头重放，
      // 听感就是「最后一个字没声」或者两轨叠成一阵风声。
      if (started) return
      started = true
      try { a.play().catch(done) } catch { done() }
    }
    try {
      a.onended = done
      a.onerror = done
      if (a.readyState >= 3) {
        go()
      } else {
        a.addEventListener('canplaythrough', go, { once: true })
        setTimeout(go, 400)
      }
    } catch { done() }
  })
}

async function preloadAudio(srcPromise) {
  try {
    const src = await srcPromise
    return src ? makeAudio(src) : null
  } catch { return null }
}

/**
 * 把一次回复的每一口气泡依次念完。
 *
 * 后端为了首响只给第一口配音频，后面几口是空的——之前这里只放 audios[0]，
 * 于是「鸡公煲呀」有声音、「昨天说好的那个嘛」没声音。现在缺的那几口当场补合成。
 *
 * 两句短句时最容易听出「中间卡一下」：所以这一句开播的同时就把下一句的
 * <audio> 预载好，播完直接接上，中间不再等取音频/解码。
 */
async function speakBubbles(bubbles, firstUrl, show) {
  const pid = props.person?.id
  const reveal = () => { try { show && show() } catch {} }
  // 多句时整段合成：后端会把句子拼成一个 wav，句间只留 _GAP_MS（100ms）。
  // 逐句各发一次请求时，下一句要等它合成完才能响，听感就是「中间空了半秒」。
  if (bubbles.length > 1) {
    const joinedText = bubbles.map(s => String(s || '').trim()).filter(Boolean).join('。')
    if (joinedText) {
      try {
        const whole = makeAudio(await api.speakUrl(joinedText, pid))
        if (whole) {
          reveal() // 文本和声音一起出现：音频合成好了才显示这几句
          try {
            if (player) { player.pause(); player.currentTime = 0 }
          } catch {}
          player = whole
          speak(Math.max(1.5, joinedText.length * 0.16), joinedText)
          await new Promise(res => {
            whole.onended = res
            whole.onerror = res
            whole.play().catch(res)
          })
          hush(true)
          URL.revokeObjectURL(whole.src)
          return
        }
      } catch {}
    }
  }
  let nextAudio = null
  reveal()
  for (let i = 0; i < bubbles.length; i++) {
    const text = String(bubbles[i] || '').trim()
    if (!text) continue
    // 预载返回的是 Promise，必须 await；少了这一步第二句拿到的是 Promise，
    // 直接当音频播就会静音（上一版就是栽在这）。
    let a = i === 0 ? (firstUrl ? makeAudio(firstUrl) : null) : await nextAudio
    nextAudio = null
    if (!a) {
      // 带上人物 id：不带就用全局默认音色，听起来会跟聊天页语音条不是同一个人、语速也不同。
      try { a = makeAudio(await api.speakUrl(text, props.person?.id)) } catch { a = null }
    }
    // 这一句开始播的同时，下一句就去取音频 + 预载
    const nextText = String(bubbles[i + 1] || '').trim()
    if (nextText) nextAudio = preloadAudio(api.speakUrl(nextText, props.person?.id))
    if (!a) continue
    // 严格单实例：上一句还没彻底停下就播下一句，两个音轨叠在一起就是「刮风声」。
    try {
      if (player && player !== a) {
        player.pause()
        player.currentTime = 0
      }
    } catch {}
    player = a
    speak(Math.max(1.2, text.length * 0.16), text) // 书虫张嘴跟着这句话
    await playAudio(a)
    try {
      if (a.src && a.src.startsWith('blob:')) URL.revokeObjectURL(a.src)
    } catch {}
    hush(true)
  }
}

async function sendVoice(blob) {
  if (!props.person?.id) { state.value = 'idle'; return }
  err.value = ''
  let gotSpeech = false
  try {
    const res = await api.callStream(blob, props.conversationId, (ev, obj) => {
      // 我自己说的话：识别一出来就上屏，不等她合成完
      if (ev === 'asr' && obj.text && !gotSpeech) { gotSpeech = true; push('me', obj.text) }
    })
    if (res?.asr && !gotSpeech) { push('me', res.asr); gotSpeech = true }
    if (res?.asr) { /* 自己在说话时书虫必须闭嘴 */ hush(true) }
    const bubbles = res?.bubbles || []
    const firstAudio = res?.audios?.[0] ? blobUrlFromBase64(res.audios[0]) : ''
    await speakBubbles(bubbles, firstAudio, () => { for (const b of bubbles) push('her', b) })
    if (res?.error) err.value = res.error
  } catch (e) {
    err.value = e.message?.includes('503')
      ? '本机语音识别还没就绪，先用右栏打字。'
      : `这一轮没接上：${e.message}`
  } finally {
    state.value = 'idle'
    hush(true)
    /* 免按键：她说完，麦克风自己再打开；这一轮确实听清了你说的才重开，免得空转。 */
    if (micReady.value && props.person?.id && gotSpeech) {
      setTimeout(() => { if (!closed && state.value === 'idle') toggleRec() }, 700)
    }
  }
}

async function say() {
  const t = text.value.trim()
  if (!t || !props.person?.id) return
  text.value = ''
  push('me', t)
  state.value = 'wait'
  err.value = ''
  try {
    const conv = props.conversationId
    const r = conv
      ? await api.sendMessage(conv, t)
      : await api.sendToPersona(props.person.id, t)
    const lines = r?.bubbles?.length ? r.bubbles : (r?.reply ? [r.reply] : [])
    if (lines.length) await speakBubbles(lines, r?.audio ? api.audioUrl(r.audio) : '', () => { for (const b of lines) push('her', b) })
    if (r?.failed) err.value = `${whoName.value}这次没接上话，再说一句试试。`
  } catch (e) {
    err.value = `没接上：${e.message}`
  } finally {
    state.value = 'idle'
  }
}

</script>

<style scoped>
.call-veil { align-items: center; justify-content: center }
.call {
  width: min(46rem, 88vw); max-height: 86vh; display: flex; flex-direction: column;
  background: linear-gradient(180deg, #fbf7ec, #f2ecdb);
  border: 1px solid var(--line); box-shadow: 0 18px 46px #2b241a44;
  padding: 1.5rem 1.9rem 1.1rem; gap: .6rem; position: relative;
}
.top { position: relative; border-bottom: 1px solid var(--line); padding-bottom: .6rem }
.top h2 { margin: .15rem 0 .3rem }
.shut { position: absolute; right: 0; top: 0; border: 0; background: none; color: #a4553f; font: inherit; cursor: pointer }
.lines { list-style: none; margin: 0; padding: .2rem 0; overflow: auto; flex: 1; min-height: 12rem }
.lines li { padding: .45rem 0; border-bottom: 1px dashed #d8d0bc66; display: flex; gap: .7rem; align-items: baseline }
.lines li.me .who { color: #7a6a4f }
.lines .who { flex: 0 0 4.2rem; font-size: .74rem; letter-spacing: .08em; color: #2f6f63 }
.lines .say { margin: 0; line-height: 1.6; font-size: .95rem }
.lines .hint { color: var(--dim); border: 0; font-size: .85rem }
.dock { display: grid; grid-template-columns: 8.5rem 1fr; gap: 1rem; align-items: center; border-top: 1px solid var(--line); padding-top: .7rem }
.mic { text-align: center }
.ring {
  width: 5.4rem; height: 5.4rem; border-radius: 50%; border: 1px solid #b8a98a;
  background: radial-gradient(circle at 50% 40%, #fffdf6, #efe6d2); color: var(--ink);
  display: inline-flex; flex-direction: column; align-items: center; justify-content: center;
  gap: .1rem; cursor: pointer; font: inherit;
}
.ring:disabled { opacity: .45; cursor: not-allowed }
.ring .glyph { font-size: 1.1rem; color: #a4553f }
.ring .cap { font-size: .78rem }
.tiny { font-size: .7rem; color: var(--dim); margin: .35rem 0 0; line-height: 1.4 }
.type { display: flex; gap: .5rem }
.type input { flex: 1 }
.foot { margin: 0; font-size: .72rem; color: var(--dim); letter-spacing: .02em }
@media (max-width: 720px) { .dock { grid-template-columns: 1fr } .mic { display: flex; gap: .8rem; align-items: center; text-align: left } }
</style>
