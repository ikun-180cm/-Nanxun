<script setup>
import { ref, nextTick, onMounted, onBeforeUnmount, watch } from 'vue'
import VoiceNote from './VoiceNote.vue'
import CallOverlay from './CallOverlay.vue'
import WarmupGate from './WarmupGate.vue'
import {
  listConversations, openConversation, loadMessages, sendMessage, sendVoice,
  audioUrl, speakUrl, personaDetail, patchPersona, deleteConversation,
  emotionDashboard, personaKb, rebuildKb, makeVoice, presence
} from './api'
import { speak, hush, emote, moodFromLabel, expression, act } from './petBus.js'
import { decideEmote } from './petMood.js'

const props = defineProps({ person: { type: Object, required: true }, book: Object, warm: Object })
const emit = defineEmits(['discard', 'notice', 'calling', 'pet-refresh'])

const view = ref('chat')
const callOpen = ref(false)
const warmReady = ref(false)   // 预热未完成时禁用寄信/传音
const text = ref('')
const messages = ref([])
const conversationId = ref(null)
const loading = ref(false)
const sending = ref(false)
const typing = ref(false)
const online = ref(true)
const inputEl = ref(null)
const bag = ref(null)
const historyOpen = ref(false)
const conversations = ref([])
const presenceLabel = ref('')
const prof = ref(null)
const saving = ref(false)
const dash = ref(null)
const kb = ref(null)
const kbBusy = ref(false)
let seq = 0
let pollTimer = null
let lastId = 0
let seenIds = {}
let audioEl = null
let audioRow = null
/* 组件卸载后，await 还没回来的异步回调不许再出声 */
let disposed = false

/* ---------- 主页（所感 / 资料库 / 手记） ---------- */
async function loadDash() {
  try { dash.value = await emotionDashboard(14) } catch (err) { dash.value = null; emit('notice', `情绪看板读取失败：${err.message || err}`) }
}
async function loadKb() {
  try { kb.value = await personaKb(props.person.id) } catch (err) { kb.value = null; emit('notice', `资料库读取失败：${err.message || err}`) }
}
async function rebuildKnowledge() {
  kbBusy.value = true
  try {
    await rebuildKb(props.person.id)
    await loadKb()
    emit('notice', '资料库已按最近的往来重排。')
  } catch (err) { emit('notice', `重建失败：${err.message || err}`) }
  finally { kbBusy.value = false }
}
function pct(n) {
  const total = (dash.value && dash.value.total) || 0
  return total ? Math.round((n / total) * 100) : 0
}

async function openProfile() {
  view.value = 'profile'
  prof.value = {
    name: props.person.name, relation: props.person.relation || '', gender: props.person.gender || '',
    personality: props.person.personality || '', speaking_style: props.person.speaking_style || '',
    background: props.person.background || ''
  }
  loadDash()
  loadKb()
  try {
    const d = await personaDetail(props.person.id)
    prof.value = {
      name: d.name || '', relation: d.relation || '', gender: d.gender || '',
      personality: d.personality || '', speaking_style: d.speaking_style || '',
      background: d.background || ''
    }
  } catch { /* 取不到就沿用列表字段 */ }
}
async function saveProfile() {
  if (!prof.value?.name.trim()) return emit('notice', '名字不能空着。')
  saving.value = true
  try {
    await patchPersona(props.person.id, {
      name: prof.value.name.trim(), relation: prof.value.relation || '',
      gender: prof.value.gender || '', personality: prof.value.personality || '',
      speaking_style: prof.value.speaking_style || '', background: prof.value.background || ''
    })
    // 顶部「正在扮演 · 关系」读的是目录里那份人物数据，这里就地同步一次，再由 Book 重拉目录
    if (props.person) {
      props.person.name = prof.value.name.trim()
      props.person.relation = prof.value.relation || ''
    }
    emit('pet-refresh')
    emit('notice', '手记已保存。')
  } catch (err) { emit('notice', `保存失败：${err.message || err}`) }
  finally { saving.value = false }
}
async function forgetConversation() {
  if (!conversationId.value) return
  if (!confirm('把这段会话的信件全部撕掉？对象本身会保留。')) return
  try {
    await deleteConversation(conversationId.value)
    conversationId.value = null
    messages.value = []
    rememberSession(0)
    emit('notice', '这一段往来已撕掉。')
    boot()
  } catch (err) { emit('notice', `删除失败：${err.message || err}`) }
}

/* ---------- 时间：跟旧 chat.vue 一样，微信式时间条 ---------- */
function parseTs(s) {
  if (!s) return 0
  const t = Date.parse(String(s).replace(/-/g, '/'))
  return Number.isNaN(t) ? 0 : t
}
function fmtTime(ts) {
  if (!ts) return ''
  const d = new Date(ts)
  const now = new Date()
  const pad = (n) => String(n).padStart(2, '0')
  const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`
  if (d.toDateString() === now.toDateString()) return hm
  const yest = new Date(now.getTime() - 86400000)
  if (d.toDateString() === yest.toDateString()) return '昨天 ' + hm
  const md = `${d.getMonth() + 1}月${d.getDate()}日`
  if (d.getFullYear() === now.getFullYear()) return `${md} ${hm}`
  return `${d.getFullYear()}年${md} ${hm}`
}
/** 首条必显；隔 5 分钟以上或跨天才再显一次。 */
function relabel() {
  let prev = 0
  for (const m of messages.value) {
    const ts = m.ts || 0
    let show = !prev
    if (prev && ts) {
      const gap = (ts - prev) / 1000
      const crossDay = new Date(prev).toDateString() !== new Date(ts).toDateString()
      show = gap >= 300 || crossDay
    }
    m.timeLabel = show && ts ? fmtTime(ts) : ''
    if (ts) prev = ts
  }
}

/* ---------- 消息映射 ---------- */
function toParts(s) {
  return (s || '').split('\n').map((x) => x.trim()).filter(Boolean)
}
/* 溯源快照：历史消息来自 m.trace（后端落库的 JSON），
   刚发出的消息来自 send 响应 r（字段是平铺的）。两种来源归一成同一结构。 */
function normalizeTrace(src) {
  if (!src) return null
  const t = src.trace || (src.emotion ? src : null)
  if (!t) return null
  const emo = t.emotion && typeof t.emotion === 'object' ? t.emotion : null
  return {
    emotion: emo ? (emo.label || emo.emotion || '') : (typeof t.emotion === 'string' ? t.emotion : ''),
    confidence: Number(t.confidence ?? emo?.confidence ?? 0),
    // 语气参考只留真正学口吻的片段；persona_kb 里 life/fact 这类是事实，
    // 已在「想起的事·已知」栏展示，塞进语气栏会让人误以为她照着事实编话。
    refs: (() => {
      const all = Array.isArray(t.refs) ? t.refs : []
      const tone = all.filter(x => !/^(life|fact|profile)$/i.test(String(x.label || '').trim()))
      return tone.length ? tone : all
    })(),
    memories: Array.isArray(t.memories) ? t.memories : [],
    facts: Array.isArray(t.facts) ? t.facts : [],
    voice: t.voice || {},
    persona: t.persona || {},
    pace: t.pace || {},
    llmMode: t.llm_mode || t.llmMode || '',
    memoryIds: Array.isArray(t.memoryIds) ? t.memoryIds
      : (Array.isArray(t.persona?.memory_v3?.injected) ? t.persona.memory_v3.injected : [])
  }
}
/* 命中脉冲：把这一轮想起的记忆 id 告诉记忆海（它在另一个 iframe 里）。
   localStorage 的 storage 事件能跨 iframe 触发，记忆海监听后射光弧。 */
function pulseMemory(ids) {
  if (!ids || !ids.length) return
  try {
    localStorage.setItem('hec.pulse', JSON.stringify({ ids, at: Date.now() }))
  } catch { /* 隐私模式忽略 */ }
}
function mapRow(m) {
  const voice = m.kind === 'voice'
  const body = String(m.content || m.transcript || '').trim() || (voice ? '[语音]' : '')
  return {
    key: 'r' + (++seq),
    id: m.id || 0,
    role: m.role === 'user' ? 'user' : 'assistant',
    text: body,
    parts: m.role === 'user' || voice ? null : toParts(body),
    emotion: (m.emotion && (m.emotion.label || m.emotion)) || '',
    audio: m.audio || '',
    voice,
    duration: Number(m.duration || 0),
    showText: false,
    trace: normalizeTrace(m),
    traceOpen: false,
    playing: false,
    ts: parseTs(m.created_at)
  }
}
function barWidth(m) {
  const secs = secsOf(m)
  return Math.min(190, 64 + secs * 6) + 'px'
}
function secsOf(m) {
  if (m.duration && m.duration > 0) return Math.max(1, Math.round(m.duration))
  const n = String(m.text || '').replace(/\s/g, '').length
  return Math.max(1, Math.round(n / 4))
}
function toggleText(m) { m.showText = !m.showText }
function toggleTrace(m) { m.traceOpen = !m.traceOpen }

/* ---------- 会话：记住上次跟谁聊到哪 ---------- */
function sessionKey() { return 'ec_chat_session_' + (props.person?.id || 0) }
function rememberSession(cid) {
  try { localStorage.setItem(sessionKey(), String(cid || 0)) } catch (e) { /* ignore */ }
}
function readSession() {
  try { return Number(localStorage.getItem(sessionKey()) || 0) } catch (e) { return 0 }
}

async function loadPresence() {
  if (!props.person?.id) return
  try {
    const p = await presence(props.person.id)
    if (p && p.label) presenceLabel.value = p.label
  } catch (e) { presenceLabel.value = '' }
}

async function refreshConversations() {
  try { conversations.value = await listConversations(props.person.id) } catch (e) { /* 列表拿不到不影响聊天 */ }
}

async function loadHistory() {
  try {
    const items = await listConversations(props.person.id)
    conversations.value = items
    const saved = readSession()
    let pick = saved ? items.find((c) => Number(c.id) === saved) : null
    if (!pick) pick = items[0] || null
    if (!pick) {
      const c = await openConversation(props.person.id)
      if (c && c.id) { pick = c; conversations.value = [c, ...items] }
    }
    if (!pick) return
    if (pick.persona_id && props.person.id && Number(pick.persona_id) !== Number(props.person.id)) return
    await openSession(pick.id)
  } catch (err) {
    emit('notice', `信页没打开：${err.message || err}`)
  }
}

async function openSession(cid) {
  conversationId.value = cid
  rememberSession(cid)
  loading.value = true
  try {
    const rows = await loadMessages(cid, 100)
    const list = rows.map(mapRow).filter((m) => m.text || m.audio)
    messages.value = list
    lastId = rows.length ? (rows[rows.length - 1].id || 0) : 0
    seenIds = {}
    rows.forEach((m) => { if (m.id) seenIds[m.id] = 1 })
    relabel()
    loading.value = false
    scrollDown()
    prefetchVoices()
  } catch (err) {
    loading.value = false
    emit('notice', `信页没打开：${err.message || err}`)
  }
}

function openHistory() { historyOpen.value = true }
async function switchSession(c) {
  historyOpen.value = false
  await openSession(c.id)
}
async function newSession() {
  historyOpen.value = false
  try {
    const r = await openConversation(props.person.id)
    const cid = (r && (r.id || (r.conversation && r.conversation.id))) || null
    if (cid) await openSession(cid)
  } catch (e) { emit('notice', '开新会话失败') }
}
async function dropSession(c) {
  try {
    await deleteConversation(c.id)
    conversations.value = conversations.value.filter((x) => x.id !== c.id)
    if (Number(c.id) === Number(conversationId.value)) {
      messages.value = []
      conversationId.value = null
      rememberSession(0)
    }
  } catch (e) { emit('notice', '删除失败') }
}

/* ---------- 轮询：ta 主动发来的消息 ---------- */
function startPoll() {
  stopPoll()
  pollTimer = setInterval(() => { pollNew() }, 20000)
}
function stopPoll() {
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null }
}
async function pollNew() {
  if (!conversationId.value) return
  try {
    const rows = await loadMessages(conversationId.value, 100, lastId)
    if (!rows.length) return
    let changed = false
    for (const m of rows) {
      if (m.role !== 'assistant') continue
      if (m.id && seenIds[m.id]) { lastId = Math.max(lastId, m.id); continue }
      if (m.id) seenIds[m.id] = 1
      messages.value.push(mapRow(m))
      lastId = Math.max(lastId, m.id || 0)
      changed = true
    }
    if (changed) { relabel(); scrollDown() }
  } catch (e) { /* 轮询失败不打扰 */ }
}

/* ---------- 合成与播放（F5–F7 / F14 / F15 / F19） ---------- */
async function synthVoice(m, silent) {
  if (!(m && m.voice && m.id)) return ''
  try {
    const r = await makeVoice(m.id)
    m.audio = (r && r.audio) || ''
    if (r && r.duration) m.duration = r.duration
    return m.audio
  } catch (e) {
    if (!silent) emit('notice', `语音没能合成出来：${e.message || e}`)
    return ''
  }
}

async function prefetchVoices() {
  const todo = messages.value.filter((m) => m && m.voice && m.id && !m.audio && !m._pref)
  for (const m of todo.slice(0, 4)) {
    m._pref = true
    const ok = await synthVoice(m, true)
    if (!ok) m._pref = false
  }
}

function playSource(m, retried) {
  if (disposed) return
  if (audioEl) { try { audioEl.pause() } catch (e) { /* ignore */ } }
  if (audioRow && audioRow !== m) audioRow.playing = false
  const a = new Audio()
  audioEl = a
  audioRow = m
  m.playing = true
  a.src = audioUrl(m.audio)
  speak(m.duration || secsOf(m), m.text || '')
  expression('talk')
  a.addEventListener('ended', () => { m.playing = false; hush(); expression(null) })
  a.addEventListener('error', async () => {
    m.playing = false
    hush()
    expression(null)
    if (!retried && m.voice && m.id) {
      m.audio = ''
      const ok = await synthVoice(m, true)
      if (ok) return playSource(m, true)
      emit('notice', '这条语音合成失败')
      return
    }
    emit('notice', '这条语音文件不见了')
  })
  a.play().catch(() => { m.playing = false })
}

async function play(m) {
  if (m.playing) {
    if (audioEl) audioEl.pause()
    m.playing = false
    return
  }
  if (!m.audio && m.voice && m.id) await synthVoice(m)
  if (!m.audio) return emit('notice', '这条没有语音')
  playSource(m, false)
}

function stopAudio() {
  if (audioEl) { try { audioEl.pause(); audioEl.src = '' } catch (e) { /* ignore */ } audioEl = null }
  if (audioRow) audioRow.playing = false
  audioRow = null
  hush()
  expression(null)
}

/* ---------- 输入与发送（F4 / F13 / F14 / F18） ---------- */
function scrollDown() {
  nextTick(() => { if (bag.value) bag.value.scrollTop = bag.value.scrollHeight })
}
function focusInput() {
  nextTick(() => inputEl.value && inputEl.value.focus())
}

async function send() {
  const value = text.value.trim()
  if (!value || sending.value || !conversationId.value || !warmReady.value) return
  text.value = ''
  focusInput()
  online.value = true
  messages.value.push({ key: 'r' + (++seq), role: 'user', text: value, ts: Date.now() })
  relabel()
  scrollDown()
  sending.value = true
  typing.value = true
  const t0 = Date.now()
  try {
    const r = await sendMessage(conversationId.value, value)
    if (r && r.conversation_id) { conversationId.value = r.conversation_id; rememberSession(r.conversation_id) }
    const reply = (r && r.reply) || '……'
    const parts = (r && r.bubbles && r.bubbles.length) ? r.bubbles.slice() : toParts(reply)
    if (r && r.reply_is_voice) parts.splice(1)
    const waits = (r && r.delays && r.delays.length) ? r.delays : [3000]
    const trace = normalizeTrace(r)
    pulseMemory(trace?.memoryIds)
    const row = {
      key: 'r' + (++seq),
      id: (r && r.assistant_message_id) || 0,
      role: 'assistant',
      text: '',
      parts: [],
      emotion: typeof r?.emotion === 'string' ? r.emotion : (r?.emotion?.label || ''),
      audio: '',
      voice: !!(r && r.reply_is_voice),
      duration: 0,
      showText: false,
      trace,
      traceOpen: false,
      playing: false,
      ts: Date.now()
    }
    if (row.id) seenIds[row.id] = 1
    const elapsed = (Date.now() - t0) / 1000
    const firstWait = waits[0] - elapsed
    if (firstWait > 0) await new Promise((res) => setTimeout(res, firstWait * 1000))
    // F14：语音条先把音频合成完再上屏；合成不出来就老实退回文字
    if (row.voice && row.id) {
      const got = await synthVoice(row, true)
      if (!got) {
        row.voice = false
        row.text = row.text || parts.join('\n')
      }
    }
    typing.value = false
    if (!(row.id && messages.value.some((x) => x.id === row.id))) messages.value.push(row)
    emote(moodFromLabel(row.emotion))
    const pet = decideEmote({ userText: value, replyText: parts.join(''), moodLabel: row.emotion })
    expression(pet.kind)
    if (pet.act) act(pet.act)
    relabel()
    for (let i = 0; i < parts.length; i += 1) {
      if (i > 0) {
        typing.value = true
        scrollDown()
        await new Promise((res) => setTimeout(res, (waits[i] || 1.5) * 1000))
        typing.value = false
      }
      row.parts.push(parts[i])
      scrollDown()
    }
    row.text = row.voice ? (r?.voice_text || parts.join('\n')) : parts.join('\n')
    lastId = Math.max(lastId, row.id || 0)
    scrollDown()
    focusInput()
  } catch (err) {
    typing.value = false
    online.value = false
    messages.value.push({ key: 'r' + (++seq), role: 'assistant', text: `连不上后端了（${err.message || '网络错误'}）`, ts: Date.now() })
    relabel()
    scrollDown()
  } finally {
    sending.value = false
    typing.value = false
  }
}

/* 发语音统一走「音笺」按钮（VoiceNote）：它负责录音/上传，这里只接收结果。 */

/* VoiceNote 走另一条路（音笺按钮）：跟旧页一样，发出后重拉并自动播她的这条 */
function dataUrlToBlob(dataUrl) {
  const [head, body] = String(dataUrl).split(',')
  const mime = /:(.*?);/.exec(head)?.[1] || 'audio/webm'
  const bin = atob(body || '')
  const buf = new Uint8Array(bin.length)
  for (let i = 0; i < bin.length; i++) buf[i] = bin.charCodeAt(i)
  return new Blob([buf], { type: mime })
}
async function onVoice(payload, done) {
  const local = payload?.audio
  if (!local || !conversationId.value) return
  const pid0 = props.person?.id
  const conv0 = conversationId.value
  typing.value = true
  try {
    const res = await sendVoice(conversationId.value, dataUrlToBlob(local), 'note.webm')
    /* 音笺寄出后可能过了几秒才回；这期间用户可能已经翻到别人那一页，
       这时再把「她的回复」播出来，就成了「在 B 的对话里听到 A 的声音」。
       只认最初那一段会话，换了人就不再碰播放。 */
    if (disposed || !pid0 || String(props.person?.id) !== String(pid0)) return
    const cid = (res && res.conversation_id) || conv0
    await openSession(cid)
    /* 不自动播放。对方回的是文字时，这里自动播「最近一条语音」尤其错得离谱。
       要听哪一条，点哪一条。 */
    done?.()
  } catch (err) {
    emit('notice', `音笺没寄出去：${err.message || err}`)
  } finally {
    typing.value = false
    scrollDown()
  }
}

/* ---------- 启动 ---------- */
async function boot() {
  if (!props.person?.id) return
  stopAudio()
  loading.value = true
  messages.value = []
  /* 每次都按「本地记住的那一段 + 服务端最新 100 条」重拉。
     不要再用登录时的预热快照：翻页回来时它会停在旧会话/旧消息上。 */
  await loadHistory()
  loadPresence()
  startPoll()
}

onMounted(boot)
/* 切人时先把上一段的声音掐掉，再按新人物重挂会话 */
watch(() => props.person?.id, () => { stopAudio(); if (view.value === 'chat') boot() })
/* 从主页回到信页时，消息区是重新挂载的，滚动位置会回到顶部——这里补一次到底。 */
watch(view, (v) => { if (v === 'chat') scrollDown() })
onBeforeUnmount(() => { disposed = true; stopPoll(); stopAudio() })

/* ---------- 顶部文案 ---------- */
function relText(v) {
  const raw = String(v || '').trim()
  const map = { lover: '恋人', family: '亲人', friend: '朋友' }
  return map[raw.toLowerCase()] || raw
}
function statusText() {
  if (!online.value) return '离线 · 先把后端起起来'
  const rel = relText(props.person?.relation)
  const who = rel ? `正在扮演 · ${rel}` : '在线'
  return presenceLabel.value ? `${who} · ${presenceLabel.value}` : who
}
function initial() { return String(props.person?.name || '?').slice(0, 1) }
function openCall() {
  if (!props.person?.id || !warmReady.value) return
  callOpen.value = true
  emit('calling', true)
}
function closeCall() {
  callOpen.value = false
  emit('calling', false)
}
</script>

<template>
  <template v-if="view==='chat'">
    <div class="chat-head">
      <div class="ch-left">
        <div class="ch-avatar">{{ initial() }}</div>
        <div>
          <div class="ch-name">{{ person.name }}</div>
          <div class="ch-sub"><i :class="['dot', online ? 'on' : '']"></i>{{ statusText() }}</div>
        </div>
      </div>
    </div>
    <div class="actions">
      <button class="secondary" @click="openProfile"><b>印</b>　{{person.name}} · 主页</button>
      <button :disabled="loading || !warmReady" @click="openCall">千里传音</button>
      <button class="secondary" @click="openHistory">聊天记录</button>
    </div>

    <div ref="bag" class="postbag" role="log" aria-label="往来消息" @scroll.stop>
      <div v-if="!messages.length && !loading" class="intro">
        <div class="intro-avatar">{{ initial() }}</div>
        <div class="intro-name">{{ person.name }}</div>
        <p class="intro-text">ta 记得你们之前说过的事，也记得自己怎么说话。随便聊点什么。</p>
      </div>
      <template v-for="(m, i) in messages" :key="m.key">
        <p v-if="m.timeLabel" class="daystamp">{{ m.timeLabel }}</p>
        <article class="letter" :class="{ mine: m.role === 'user' }">
          <small>{{ m.role === 'user' ? '我 · 去信' : person.name + ' · 来信' }}</small>
          <template v-if="m.voice">
            <div class="vb" :style="{ minWidth: barWidth(m) }" @click="play(m)">
              <span class="vb-ico">{{ m.playing ? '■' : '▶' }}</span>
              <span class="vb-wave"><i></i><i></i><i></i></span>
              <span class="vb-sec">{{ secsOf(m) }}″</span>
            </div>
            <p v-if="m.showText" class="heard">{{ m.text }}</p>
            <div class="bubble-tools">
              <span class="tool" @click="toggleText(m)">{{ m.showText ? '收起' : '转文字' }}</span>
              <span v-if="m.trace" class="tool" @click="toggleTrace(m)">{{ m.traceOpen ? '收起来路' : '为什么这么说' }}</span>
            </div>
          </template>
          <template v-else>
            <p v-if="m.parts && m.parts.length">
              <span v-for="(part, j) in m.parts" :key="j" class="part">{{ part }}</span>
            </p>
            <p v-else>{{ m.text }}</p>
            <div class="bubble-tools">
              <span v-if="m.emotion" class="emo">{{ m.emotion }}</span>
              <span v-if="m.audio" class="tool" @click="play(m)">{{ m.playing ? '停止' : '听' }}</span>
              <span v-if="m.trace" class="tool" @click="toggleTrace(m)">{{ m.traceOpen ? '收起来路' : '为什么这么说' }}</span>
            </div>
          </template>
          <div v-if="m.traceOpen && m.trace" class="trace-panel">
            <div class="trace-head"><span class="trace-glyph">◇</span>这一句是怎么来的</div>
            <div class="trace-row" v-if="(m.trace.memories && m.trace.memories.length) || (m.trace.facts && m.trace.facts.length)">
              <span class="trace-label">想起的事</span>
              <div class="trace-body">
                <div v-for="(x, j) in m.trace.memories" :key="'tm' + j" class="trace-ev">
                  <span class="trace-ev-text">{{ x.content }}</span>
                  <span v-if="x.similarity" class="trace-match" :title="Math.round(x.similarity * 100) + '% 契合'">
                    <span class="trace-bar"><i :style="{ width: Math.max(4, Math.round(x.similarity * 100)) + '%' }"></i></span>
                    <em>{{ Math.round(x.similarity * 100) }}</em>
                  </span>
                </div>
                <div v-for="(x, j) in m.trace.facts" :key="'tf' + j" class="trace-ev">
                  <span class="trace-fact-tag">{{ x.subject === 'persona' ? '她的事' : x.subject === 'user' ? '你的事' : '已知' }}</span>
                  <span class="trace-ev-text">{{ x.content }}</span>
                </div>
              </div>
            </div>
            <div class="trace-row" v-else>
              <span class="trace-label">想起的事</span>
              <div class="trace-body trace-dim">这句没有调用记忆，顺着当下聊的接的。</div>
            </div>
            <div class="trace-row" v-if="m.trace.refs && m.trace.refs.length">
              <span class="trace-label">语气参考</span>
              <div class="trace-body">
                <div v-for="(x, j) in m.trace.refs" :key="'tr' + j" class="trace-ev">
                  <span class="trace-ev-text">{{ x.text || x.source || x.label }}</span>
                  <span v-if="x.similarity" class="trace-match" :title="Math.round(x.similarity * 100) + '% 像'">
                    <span class="trace-bar"><i :style="{ width: Math.max(4, Math.round(x.similarity * 100)) + '%' }"></i></span>
                    <em>{{ Math.round(x.similarity * 100) }}</em>
                  </span>
                </div>
              </div>
            </div>
            <div class="trace-row">
              <span class="trace-label">说话的语气</span>
              <div class="trace-body trace-tone">
                <span class="trace-chip">{{ m.trace.emotion || '平静' }}</span>
                <span v-if="m.trace.confidence" class="trace-match" :title="'把握 ' + Math.round(m.trace.confidence * 100) + '%'">
                  <span class="trace-bar"><i :style="{ width: Math.max(4, Math.round(m.trace.confidence * 100)) + '%' }"></i></span>
                  <em>{{ Math.round(m.trace.confidence * 100) }}</em>
                </span>
                <span class="trace-voice">{{ m.trace.voice?.source || '默认' }}发声</span>
              </div>
            </div>
            <div class="trace-foot">{{ m.trace.persona?.name || person.name }}的口吻 · <i>{{ m.trace.llmMode === 'live' ? '现场生成' : '本地生成' }}</i></div>
          </div>
        </article>
      </template>
      <div v-if="typing" class="letter typing"><i></i><i></i><i></i></div>
      <i ref="end" />
    </div>

    <WarmupGate compact @ready="warmReady=true" />
    <form @submit.prevent="send">
      <label for="letter-body">写给 {{person.name}}</label>
      <div class="composer">
        <textarea id="letter-body" ref="inputEl" v-model="text"
                  :placeholder="warmReady ? '今天有什么想说的？（Enter 寄出，Shift+Enter 换行）' : '服务预热中，请稍候…'"
                  :disabled="!warmReady"
                  @keydown.enter.exact.prevent="send" @keydown.shift.enter.stop />
        <VoiceNote v-if="warmReady" @send="onVoice" @notice="emit('notice',$event)" />
      </div>
      <button class="primary" :disabled="!warmReady || !text.trim() || sending">{{ sending ? '正在寄出…' : '寄出　→' }}</button>
    </form>

    <div v-if="historyOpen" class="mask" @click="historyOpen = false">
      <div class="sheet" @click.stop>
        <div class="sheet-head">
          <b>聊天记录</b>
          <span class="link" @click="newSession">开新的一段</span>
        </div>
        <div class="conv-list">
          <div v-for="c in conversations" :key="c.id"
               :class="['conv-row', Number(c.id) === Number(conversationId) ? 'on' : '']"
               @click="switchSession(c)">
            <div class="conv-main">
              <span class="conv-title">{{ c.title || '新对话' }}</span>
              <span class="conv-sub">{{ c.updated_at || '' }} · {{ c.message_count || 0 }} 条</span>
            </div>
            <span class="link danger" @click.stop="dropSession(c)">删除</span>
          </div>
          <p v-if="!conversations.length" class="note">还没有聊天记录</p>
        </div>
      </div>
    </div>
  </template>

  <template v-else>
    <button class="link" @click="view='chat'">← 回信页</button>
    <h2>{{person.name}} 的手记</h2>
    <p class="note">往来 {{messages.length}} 封 · 会话 {{conversationId || '—'}}</p>
    <template v-if="prof">
      <label for="pf-name">名字</label>
      <input id="pf-name" v-model="prof.name" maxlength="32" />
      <label for="pf-rel">你们是什么关系</label>
      <select id="pf-rel" v-model="prof.relation">
        <option value="lover">恋人</option>
        <option value="friend">朋友</option>
      </select>
      <label for="pf-sex">性别</label>
      <select id="pf-sex" v-model="prof.gender">
        <option value="female">女生（她）</option>
        <option value="male">男生（他）</option>
        <option value="">不标注</option>
      </select>
      <label for="pf-ps">说话方式</label>
      <textarea id="pf-ps" v-model="prof.speaking_style" placeholder="用词、句法、语气，从聊天记录里蒸馏出来的那一段。" />
      <label for="pf-pe">性格</label>
      <textarea id="pf-pe" v-model="prof.personality" placeholder="这是个什么样的人。" />
      <label for="pf-bg">背景</label>
      <textarea id="pf-bg" v-model="prof.background" placeholder="你们怎么认识的、正在发生的事。" />
      <div class="actions">
        <button class="primary" :disabled="saving" @click="saveProfile">{{ saving ? '正在落笔…' : '保存手记' }}</button>
        <button class="secondary" :disabled="!conversationId" @click="forgetConversation">撕掉这一段往来</button>
      </div>
      <section v-if="dash" class="folio">
        <header><b>所感 · 近 {{ dash.days }} 天</b><span>{{ dash.total }} 次心跳 · 最常出现「{{ dash.top_emotion }}」· 低落占 {{ Math.round(dash.negative_ratio * 100) }}%</span></header>
        <ul class="bars">
          <li v-for="(n, k) in dash.distribution" :key="k">
            <span class="k">{{ k }}</span>
            <i class="bar"><em :style="{ width: pct(n) + '%' }"></em></i>
            <span class="n">{{ n }}</span>
          </li>
        </ul>
      </section>
      <section v-if="kb" class="folio">
        <header>
          <b>资料库</b>
          <span>{{ kb.items || 0 }} 条 · {{ kb.size_kb || 0 }} KB · {{ kb.mode || '未建' }}</span>
        </header>
        <p class="note">这些是从往来里抽出来、供 ta 回信时翻查的条目；改了手记不用重建，新的往来会自动补进去。</p>
        <div class="actions">
          <button class="secondary" :disabled="kbBusy" @click="rebuildKnowledge">{{ kbBusy ? '正在重排…' : '重建资料库' }}</button>
        </div>
      </section>
    </template>
    <button class="link danger" @click="emit('discard')">将此对象移入回收站</button>
  </template>

  <CallOverlay
    v-if="callOpen"
    :person="person"
    :conversation-id="conversationId"
    @close="closeCall"
    @notice="emit('notice', $event)"
  />
</template>

<style scoped>
.chat-head{display:flex;align-items:center;justify-content:space-between;padding:.15rem 0 .55rem;border-bottom:1px solid rgba(47,58,54,.12);margin-bottom:.55rem}
.ch-left{display:flex;align-items:center;gap:.6rem}
.ch-avatar{width:2.2rem;height:2.2rem;border-radius:50%;display:grid;place-items:center;background:#efe6cd;color:#6f5238;font-family:var(--serif);font-size:1rem}
.ch-name{font-family:var(--serif);font-size:1.05rem;color:var(--ink)}
.ch-sub{font-size:.76rem;color:#8a7a5e;display:flex;align-items:center;gap:.32rem;margin-top:.1rem}
.ch-sub .dot{width:.34rem;height:.34rem;border-radius:50%;background:#bbb;display:inline-block}
.ch-sub .dot.on{background:#5c8a6e}

.postbag{display:flex;flex-direction:column;gap:.85rem;height:clamp(8rem,32vh,25rem);overflow:auto;overscroll-behavior:contain;margin:.85rem 0;padding:.9rem .4rem;border-block:1px solid #c6bca4;scrollbar-width:thin}
.note{color:var(--dim);font-size:.82rem;margin:.3rem 0 .8rem}
.intro{text-align:center;padding:2.2rem 0 1rem}
.intro-avatar{width:3.4rem;height:3.4rem;margin:0 auto .8rem;border-radius:50%;background:#efe6cd;color:#6f5238;display:grid;place-items:center;font-family:var(--serif);font-size:1.4rem}
.intro-name{font-family:var(--serif);font-size:1.1rem;margin-bottom:.5rem;color:var(--ink)}
.intro-text{font-size:.85rem;color:#8a7a5e;line-height:1.8;max-width:20rem;margin:0 auto}
.letter{align-self:flex-start;max-width:83%;min-width:0;padding:.6rem .85rem;border:1px solid #d7cab0;border-left:3px solid #ad925d;background:#f8f1de;border-radius:0 .6rem .6rem .5rem}
.letter.mine{align-self:flex-end;background:#e1e8db;border-color:#bbc8b5;border-left-width:1px;border-right:3px solid #5d7e70;border-radius:.6rem 0 .5rem .6rem}
.letter small{font:.73rem var(--serif);color:#735c38}.mine small{color:#3c6457}
.letter p{white-space:pre-wrap;overflow-wrap:anywhere;margin:.3rem 0 0}
.part{display:block}
.letter .heard{font:inherit;color:#4a3f2c}
.bubble-tools{display:flex;align-items:center;gap:.6rem;margin-top:.3rem;font-size:.72rem;color:#8a7a5e}
.emo{color:#7a6c50}
.tool{cursor:pointer;border-bottom:1px dotted #b9a877}
.tool:hover{color:#4a3f2c}
/* 溯源面板：克制的档案卡。标签列固定宽、内容自适应，契合度用细光谱条表达，
   整体退到气泡之后——它是「解释」，不该抢「来信」的视觉。 */
.trace-panel{margin-top:.5rem;padding:.55rem .1rem .1rem;border-top:1px solid #c9ba96aa;font-size:.74rem;line-height:1.55}
.trace-head{display:flex;align-items:center;gap:.35rem;color:#6f5a3a;margin:0 0 .4rem .1rem;font-size:.73rem;letter-spacing:.06em}
.trace-glyph{color:#a4553f;font-size:.8rem;line-height:1}
.trace-row{display:grid;grid-template-columns:3.9rem minmax(0,1fr);gap:.45rem;align-items:start;padding:.24rem .1rem;border-top:1px dotted #c9ba9655}
.trace-row:first-of-type{border-top:0}
.trace-label{color:#8a7a5e;font-size:.72rem;line-height:1.5;padding-top:.05rem}
.trace-body{min-width:0;color:#463b2a;overflow-wrap:anywhere}
.trace-ev{display:flex;align-items:center;gap:.4rem;margin:.04rem 0}
.trace-ev-text{flex:1;min-width:0}
.trace-fact-tag{flex:0 0 auto;padding:.01rem .3rem;border:1px solid #b9c4a8;border-radius:3px;color:#6b7a52;font-size:.64rem;white-space:nowrap}
.trace-match{display:inline-flex;align-items:center;gap:.28rem;flex:0 0 auto}
.trace-bar{display:inline-block;width:2.6rem;height:3px;border-radius:2px;background:#c9ba9655;overflow:hidden}
.trace-bar i{display:block;height:100%;border-radius:2px;background:linear-gradient(90deg,#ad925d,#a4553f)}
.trace-match em{font-style:normal;font-variant-numeric:tabular-nums;color:#8a6f4d;font-size:.68rem;min-width:1.2rem;text-align:right}
.trace-dim{color:#9a8460}
.trace-tone{display:flex;align-items:center;gap:.5rem;flex-wrap:wrap}
.trace-chip{display:inline-block;padding:.02rem .42rem;border:1px solid #c9ba96;border-radius:999px;color:#6f5a3a;font-size:.7rem}
.trace-voice{color:#8a7a5e;font-size:.7rem}
.trace-foot{margin:.4rem 0 0 .1rem;padding-top:.3rem;border-top:1px dotted #c9ba9655;color:#9a8460;font-size:.68rem}
.trace-foot i{font-style:normal;color:#a4553f}

.vb{display:flex;align-items:center;gap:.5rem;height:1.4rem;cursor:pointer;margin:.45rem 0 .1rem}
.vb-ico{font-size:.7rem;opacity:.8;line-height:1}
.vb-wave{display:flex;align-items:center;gap:3px;flex:1;color:#8c6a4f}
.vb-wave i{width:3px;border-radius:2px;background:currentColor;opacity:.45}
.vb-wave i:nth-child(1){height:6px}.vb-wave i:nth-child(2){height:12px}.vb-wave i:nth-child(3){height:8px}
.vb-sec{font-family:var(--serif);font-size:.76rem;color:#7a6c50}

.typing{border-style:dashed;padding:.55rem .8rem;display:flex;gap:.28rem;align-items:center}
.typing i{width:.34rem;height:.34rem;border-radius:50%;background:#a8977a;display:inline-block;animation:tb 1.1s infinite}
.typing i:nth-child(2){animation-delay:.15s}.typing i:nth-child(3){animation-delay:.3s}
@keyframes tb{0%,60%,100%{opacity:.25;transform:translateY(0)}30%{opacity:1;transform:translateY(-2px)}}

.daystamp{align-self:center;margin:.35rem 0;font:.72rem var(--serif);letter-spacing:.12em;color:#8b7c5e;background:#f0e8d3aa;border:1px solid #ddd0b6;border-radius:999px;padding:.12rem .7rem}

.composer{display:flex;gap:.4rem;align-items:flex-end;flex-wrap:wrap;margin-bottom:.5rem}
.composer textarea{flex:1 1 12rem;min-width:0;min-height:3.5rem}

.empty{font-family:var(--serif)}

.mask{position:fixed;inset:0;background:rgba(38,33,27,.35);display:grid;place-items:center;z-index:40}
.sheet{width:min(24rem,86vw);max-height:70vh;display:flex;flex-direction:column;background:#f6efdd;border:1px solid #d7cab0;border-radius:.7rem;box-shadow:0 18px 48px rgba(38,33,27,.28);padding:.9rem 1rem}
.sheet-head{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:.6rem}
.sheet-head b{font-family:var(--serif);font-size:1rem}
.conv-list{overflow:auto;display:flex;flex-direction:column;gap:.35rem}
.conv-row{display:flex;justify-content:space-between;align-items:center;gap:.6rem;padding:.5rem .6rem;border:1px solid transparent;border-radius:.5rem;cursor:pointer}
.conv-row:hover,.conv-row.on{background:#efe7d2;border-color:#ddd0b6}
.conv-main{display:flex;flex-direction:column;gap:.15rem}
.conv-title{font-size:.9rem;color:var(--ink)}
.conv-sub{font-size:.72rem;color:#8a7a5e}
.link{cursor:pointer;color:#5d7e70;font-size:.82rem}
.link.danger{color:#a0533f}

.folio{margin:1.1rem 0 .4rem;border-top:1px solid rgba(47,58,54,.14);padding-top:.7rem}
.folio header{display:flex;justify-content:space-between;align-items:baseline;gap:1rem;flex-wrap:wrap}
.folio header b{font-family:var(--serif);font-size:1rem;color:var(--ink)}
.folio header span{font-size:.76rem;color:#8a7a5e}
.folio .note{margin:.4rem 0 .5rem}
.bars{list-style:none;margin:.5rem 0 0;padding:0;display:grid;gap:.3rem}
.bars li{display:grid;grid-template-columns:3.6rem 1fr 2.2rem;align-items:center;gap:.55rem;font-size:.78rem;color:#6f6350}
.bars .bar{display:block;height:6px;background:rgba(47,58,54,.10);border-radius:3px;overflow:hidden}
.bars .bar em{display:block;height:100%;background:#5c7f6e;border-radius:3px}
.bars .n{text-align:right;font-variant-numeric:tabular-nums}
</style>
