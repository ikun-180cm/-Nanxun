<template>
  <div class="veil" @click.self="emit('close')">
    <section class="drawer">
      <header class="head">
        <p class="kicker">THE ARCHIVE</p>
        <h2>{{ person?.name ? person.name + '的记忆' : '记忆' }}</h2>
        <p class="note">右侧翻检、可删可留。改过的内容会留在冲突记录里，不会静默消失。</p>
        <button class="shut" @click="emit('close')" aria-label="收起">收起 ×</button>
      </header>

      <div class="tabs">
        <button v-for="t in tabs" :key="t.k" :class="['hash', { on: tab === t.k }]" @click="tab = t.k">
          {{ t.label }}<em v-if="t.count != null">{{ t.count }}</em>
        </button>
        <input v-model.trim="q" class="seek" type="search" placeholder="在这页里找…">
      </div>

      <p v-if="err" class="notice">{{ err }}</p>
      <p v-if="loading" class="empty">翻页中…</p>

      <!-- 旧系统的记忆海：一张会自己漂的 3D 星图，点一颗看原文 -->
      <iframe v-else-if="tab === 'sea'" class="sea" :src="seaSrc" title="记忆海"></iframe>

      <!-- 记忆年表：按天倒序，看一条记忆哪天诞生、被想起几次、属于哪一层 -->
      <div v-else-if="tab === 'chronicle'" class="chronicle">
        <p class="chronicle-lead">从 {{ person?.name || 'ta' }} 的视角回看：文中的「我」是 ta 自己，「她/他」是你。时间从上往下，小圆点越多说明被想起得越频繁。</p>
        <div v-for="g in chronicle" :key="g.day" class="chrono-day">
          <div class="chrono-date">{{ g.day }}<em>{{ g.items.length }} 条</em></div>
          <div class="chrono-items">
            <div v-for="n in g.items" :key="n.id" class="chrono-item" :class="'tier-' + String(n.slot || 'T1').toLowerCase()">
              <span class="chrono-slot">{{ slotLabel[String(n.slot || 'T1').toUpperCase()] || n.slot }}</span>
              <span class="chrono-text">{{ n.display || n.value }}</span>
              <span class="chrono-dots" :title="retentionHint(n)">
                <i v-for="d in 5" :key="d" :class="{ on: d <= hitDots(n) }"></i>
              </span>
            </div>
          </div>
        </div>
        <p v-if="!chronicle.length" class="empty">还没有记下什么。</p>
      </div>

      <!-- 陪伴周报：一段时间的回看 -->
      <div v-else-if="tab === 'report'" class="weekly">
        <div class="weekly-bar">
          <span>回看</span>
          <button v-for="d in [7, 30]" :key="d" :class="['hash', { on: reportDays === d }]" @click="reportDays = d; loadReport()">{{ d === 7 ? '这一周' : '这一个月' }}</button>
          <button class="link" :disabled="reportBusy" @click="loadReport()">{{ reportBusy ? '翻页中…' : '重新翻一遍' }}</button>
        </div>
        <template v-if="report">
          <div class="weekly-card">
            <p class="weekly-kicker">{{ report.name }} · {{ report.range.from }} 至 {{ report.range.to }}</p>
            <p class="weekly-summary">{{ report.summary }}</p>
          </div>
          <div class="diary-box" :class="{ playing: diaryPlaying }">
            <div class="diary-head">
              <span><i class="diary-quill">✎</i> 今日语音日记</span>
              <button class="diary-play" :disabled="diaryPlaying && !diaryAudio" @click="playDiary()">
                <i class="dp-ico">{{ diaryPlaying ? '❚❚' : '▶' }}</i>{{ diaryPlaying ? '停止' : '用 ta 的声音念给我听' }}
              </button>
            </div>
            <div class="diary-wave" aria-hidden="true"><i v-for="n in 28" :key="n" :style="{ '--n': n }"></i></div>
            <p class="diary-text">{{ diary?.text || '点一下，让 ta 用声音说说今天。' }}</p>
            <p class="diary-note">点播时才合成一次，用完即走，不额外消耗云端额度。</p>
          </div>
          <div class="weekly-grid">
            <div class="weekly-stat"><i class="ws-ico">✎</i><b>{{ report.stats.messages }}</b><span>句对话</span></div>
            <div class="weekly-stat"><i class="ws-ico">↗</i><b>{{ report.stats.proactive }}</b><span>次主动找你</span></div>
            <div class="weekly-stat"><i class="ws-ico">✦</i><b>{{ report.stats.new_memories }}</b><span>件新记住的事</span></div>
            <div class="weekly-stat"><i class="ws-ico">⟲</i><b>{{ report.stats.total_hits }}</b><span>次旧事被想起</span></div>
          </div>
          <div v-if="report.lead_memory" class="weekly-lead">
            <span class="lead-mark">“</span>
            <span class="lead-body"><em>最挂心的一句</em>{{ report.lead_memory }}</span>
          </div>
        </template>
        <p v-else class="empty">{{ reportBusy ? '正在翻这段日子…' : '点一下「重新翻一遍」看看这段日子的记录。' }}</p>
      </div>

      <!-- 关系事件册：把值得回看的共同时刻做成一页页卡片 -->
      <div v-else-if="tab === 'moments'" class="moments">
        <p class="chronicle-lead">从 {{ person?.name || 'ta' }} 的视角回看共同经历：文中的「我」是 ta，「她/他」是你。</p>
        <div v-for="ch in (moments?.chapters || [])" :key="ch.key" class="moment-chapter">
          <div class="moment-head">
            <span class="moment-icon" :data-ch="ch.key">{{ glyphOf(ch.key) }}</span>
            <span class="moment-title">{{ ch.label }}<em>{{ ch.no }}</em></span>
            <i>{{ ch.items.length }} 条</i>
          </div>
          <div class="moment-cards">
            <div v-for="(it, j) in ch.items" :key="j" class="moment-card" :style="{ '--card-i': j % 4 }">
              <span class="moment-corner"></span>
              <p>{{ it.text }}</p>
              <span class="moment-tag">{{ it.source }}<template v-if="it.hits"> · 想起 {{ it.hits }} 次</template></span>
            </div>
          </div>
        </div>
        <p v-if="moments && !moments.chapters.length" class="empty">还没攒下够多的共同经历。</p>
        <p v-if="!moments" class="empty">正在翻这几个篇章…</p>
      </div>

      <template v-else>
        <ul v-if="tab === 'facts'" class="rows">
          <li v-for="it in shown.facts" :key="'f' + it.id">
            <p class="line">{{ it.content }}</p>
            <p class="meta">{{ it.category || '记忆' }} · 重要 {{ it.importance }} · 被想起 {{ it.hit_count }} 次<template v-if="it.retention != null"> · 留存 {{ (it.retention * 100).toFixed(0) }}%</template></p>
            <button class="link" @click="dropFact(it)">删</button>
          </li>
          <li v-if="!shown.facts.length" class="empty">这一页还没有事实。</li>
        </ul>

        <ul v-else-if="tab === 'examples'" class="rows">
          <li v-for="it in shown.examples" :key="'e' + it.id">
            <p class="line">{{ it.text || it.content }}</p>
            <p class="meta">{{ it.situation || '原话' }}</p>
          </li>
          <li v-if="!shown.examples.length" class="empty">这一页还没有原话。</li>
        </ul>

        <ul v-else class="rows">
          <li v-for="it in shown.nodes" :key="'n' + it.id">
            <p class="line">{{ it.value }}</p>
            <p class="meta">{{ slotName(it.slot) }} · 重要 {{ it.importance }} · 被想起 {{ it.hit_count }} 次 · {{ age(it.age_days) }}</p>
            <button class="link" @click="editNode(it)">改</button>
            <button class="link del" @click="dropNode(it)">删</button>
          </li>
          <li v-if="!shown.nodes.length" class="empty">这一页还没有记忆。</li>
        </ul>
      </template>

      <!-- 改一条记忆：旧正文不会消失，会留在冲突记录里 -->
      <div v-if="editing" class="sheet" @click.self="cancelEdit">
        <p class="kicker">REVISE</p>
        <p class="tip">改完，旧内容会留在冲突记录里，不会静默消失。</p>
        <textarea v-model.trim="edit.value" rows="4" />
        <label class="imp">重要 <input v-model.number="edit.importance" type="range" min="0.1" max="3" step="0.1">{{ Number(edit.importance).toFixed(1) }}</label>
        <div class="acts">
          <button class="primary" @click="saveEdit">保存并合上</button>
          <button class="secondary" @click="cancelEdit">算了</button>
        </div>
      </div>

      <footer class="foot">
        <button class="secondary" @click="load">刷新</button>
        <button class="secondary" :disabled="!pid" @click="dump">汇出</button>
        <span class="note">{{ summary }}</span>
      </footer>
    </section>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted, watch } from 'vue'
import * as api from './api'

const props = defineProps({ person: Object })
const emit = defineEmits(['close', 'notice'])

const tab = ref('facts')
const q = ref('')
const loading = ref(true)
const err = ref('')
const facts = ref([])
const examples = ref([])
const nodes = ref([])
const report = ref(null)
const reportDays = ref(7)
const reportBusy = ref(false)
const moments = ref(null)
const diary = ref(null)
const diaryPlaying = ref(false)
let diaryAudio = null

const pid = computed(() => props.person?.id || '')
// v 参数用于击穿 iframe 的 HTML 缓存：改了 /sea 页面代码就递增它，
// 否则浏览器会拿缓存的旧 HTML（数据重新拉了、但渲染逻辑还是旧的）。
const seaSrc = computed(() => (pid.value ? `/sea/index.html?persona_id=${pid.value}&v=12` : ''))
const tabs = computed(() => [
  { k: 'sea', label: '星图', count: null },
  { k: 'chronicle', label: '年表', count: null },
  { k: 'report', label: '周报', count: null },
  { k: 'moments', label: '事件册', count: null },
  { k: 'nodes', label: '记忆条目', count: nodes.value.length },
  { k: 'facts', label: '事实', count: facts.value.length },
  { k: 'examples', label: '原话', count: examples.value.length },
])

const slotLabel = { T0: '会淡忘', T1: '短期', T2: '长期', T3: '刻进去了' }
// 事件册五个主题的图形标记（纯字符，离线可用）；未知主题给一个通用书签。
const momentGlyph = { milestone: '❦', together: '✈', routine: '☼', affection: '♡', feelings: '✿' }
const glyphOf = (key) => momentGlyph[key] || '✧'
/* 年表：按记忆入库日期倒序分组，把「诞生 / 被强化 / 在淡忘」画成一条时间线。
   强化次数(hit_count)用小圆点表示，命中越多越亮；age 越大越靠后。 */
const chronicle = computed(() => {
  const groups = new Map()
  for (const n of nodes.value) {
    const day = String(n.ingest_at || '').slice(0, 10) || '未知日期'
    if (!groups.has(day)) groups.set(day, [])
    groups.get(day).push(n)
  }
  return [...groups.entries()]
    .sort((a, b) => (a[0] < b[0] ? 1 : a[0] > b[0] ? -1 : 0))
    .map(([day, items]) => ({
      day,
      items: items.sort((a, b) => Number(b.hit_count || 0) - Number(a.hit_count || 0)),
    }))
})
function hitDots(n) {
  return Math.min(5, Math.max(0, Number(n.hit_count || 0)))
}
function retentionHint(n) {
  const tier = String(n.slot || 'T1').toUpperCase()
  const hits = Number(n.hit_count || 0)
  if (tier === 'T3') return '不会淡忘'
  if (hits >= 3) return `被想起 ${hits} 次 · 记得牢`
  if (hits > 0) return `被想起 ${hits} 次`
  return tier === 'T0' ? '容易淡忘' : '还没被想起'
}

const summary = computed(() => {
  if (!pid.value) return '先在目录里选一个人。'
  return `共 ${facts.value.length} 条事实 · ${examples.value.length} 句原话 · ${nodes.value.length} 条记忆`
})

const slotName = (s) => ({ T0: '马上会淡', T1: '短期', T2: '长期', T3: '刻进去的' })[s] || s || '记忆'
const age = (d) => (d == null ? '' : d < 1 ? '今天的事' : d < 30 ? `${Math.round(d)} 天前` : `${Math.round(d / 30)} 个月前`)
const hit = (it, keys) => keys.some((k) => String(it[k] || '').toLowerCase().includes(String(q.value).toLowerCase()))

const shown = computed(() => {
  const f = q.value ? facts.value.filter((i) => hit(i, ['content', 'category'])) : facts.value
  const e = q.value ? examples.value.filter((i) => hit(i, ['text', 'content', 'situation'])) : examples.value
  const n = q.value ? nodes.value.filter((i) => hit(i, ['value', 'evidence'])) : nodes.value
  return { facts: f.slice(0, 400), examples: e.slice(0, 400), nodes: n.slice(0, 400) }
})

async function load() {
  if (!pid.value) return
  loading.value = true
  err.value = ''
  try {
    const [f, e, g] = await Promise.allSettled([
      api.listFacts(pid.value),
      api.listExamples(pid.value),
      api.memoryGraph(pid.value),
    ])
    facts.value = f.status === 'fulfilled' ? (f.value.items || []) : []
    examples.value = e.status === 'fulfilled' ? (e.value.items || []) : []
    nodes.value = g.status === 'fulfilled' ? (g.value.nodes || []) : []
    const bad = [f, e, g].find((x) => x.status === 'rejected')
    if (bad) err.value = `有一部分没翻到：${bad.reason?.message || '请求失败'}`
  } finally {
    loading.value = false
  }
}

watch(tab, (v) => {
  if (v === 'report' && !report.value) loadReport()
  if (v === 'moments' && !moments.value) loadMoments()
})

async function loadMoments() {
  if (!pid.value) return
  try {
    moments.value = await api.relationshipMoments(pid.value)
  } catch (e) {
    err.value = `事件册没翻出来：${e.message}`
  }
}

async function playDiary() {
  if (!pid.value) return
  if (diaryPlaying.value) {
    if (diaryAudio) { diaryAudio.pause(); diaryAudio = null }
    diaryPlaying.value = false
    return
  }
  try {
    if (!diary.value) diary.value = await api.diaryText(pid.value)
    diaryPlaying.value = true
    const url = await api.speakUrl(diary.value.text, pid.value)
    if (!url) throw new Error('声音没合成出来')
    diaryAudio = new Audio(url)
    diaryAudio.onended = () => { diaryPlaying.value = false; diaryAudio = null }
    diaryAudio.onerror = () => { diaryPlaying.value = false; err.value = '这段日记没播出声来' }
    await diaryAudio.play()
  } catch (e) {
    diaryPlaying.value = false
    err.value = `语音日记没生成：${e.message}`
  }
}

async function loadReport() {
  if (!pid.value) return
  reportBusy.value = true
  try {
    report.value = await api.weeklyReport(pid.value, reportDays.value)
  } catch (e) {
    err.value = `周报没翻出来：${e.message}`
  } finally {
    reportBusy.value = false
  }
}

async function dropFact(it) {
  if (!confirm(`删掉这条事实？\n\n${it.content}`)) return
  try {
    await api.deleteFact(pid.value, it.id)
    facts.value = facts.value.filter((x) => x.id !== it.id)
    emit('notice', '删掉了一条事实。')
  } catch (e) { err.value = `删除失败：${e.message}` }
}

async function dropNode(it) {
  if (!confirm(`删掉这条记忆？\n\n${it.value}`)) return
  try {
    await api.deleteMemoryItem(it.id)
    nodes.value = nodes.value.filter((x) => x.id !== it.id)
    emit('notice', '删掉了一条记忆。')
  } catch (e) { err.value = `删除失败：${e.message}` }
}

// 改一条记忆：正文改了后端会把旧文写进 conflict_note，
// 这里只负责让人看清「改的是什么、旧的在哪儿」。
const editing = ref(null)
const edit = reactive({ value: '', importance: 1 })

function editNode(it) {
  editing.value = it
  edit.value = it.value || ''
  edit.importance = Number(it.importance || 1)
}
function cancelEdit() { editing.value = null }

async function saveEdit() {
  const it = editing.value
  if (!it) return
  if (!edit.value.trim()) { err.value = '正文不能空着。'; return }
  try {
    await api.updateMemoryItem(it.id, { value: edit.value.trim(), importance: edit.importance })
    it.value = edit.value.trim()
    it.importance = edit.importance
    emit('notice', '改好了。旧的那句留在冲突记录里。')
    editing.value = null
  } catch (e) { err.value = `没改成：${e.message}` }
}

async function dump() {
  if (!pid.value) return
  try {
    const data = await api.memoryExport(pid.value)
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' })
    const a = document.createElement('a')
    a.href = URL.createObjectURL(blob)
    a.download = `nanxun-memory-${props.person?.name || pid.value}-${new Date().toISOString().slice(0, 10)}.json`
    a.click()
    setTimeout(() => URL.revokeObjectURL(a.href), 4000)
    emit('notice', '已汇出这一份记忆。')
  } catch (e) { err.value = `汇出失败：${e.message}` }
}

onMounted(load)
</script>

<style scoped>
.drawer {
  position: absolute; top: 0; right: 0; bottom: 0; width: min(34rem, 52vw);
  display: flex; flex-direction: column; gap: .6rem;
  padding: 1.6rem 1.9rem 1.2rem;
  background: linear-gradient(180deg, #fbf7ec, #f4eedd);
  border-left: 1px solid var(--line);
  box-shadow: -12px 0 32px #3f3a2c33;
  animation: slide .26s ease-out;
}
@keyframes slide { from { transform: translateX(1.4rem); opacity: .2 } to { transform: none; opacity: 1 } }
.head { position: relative }
.head h2 { margin: .1rem 0 .2rem }
.shut { position: absolute; right: 0; top: 0; border: 0; background: none; color: var(--dim); cursor: pointer; font: inherit }
.tabs { display: flex; align-items: center; gap: .5rem; flex-wrap: wrap; border-bottom: 1px solid var(--line); padding-bottom: .5rem }
.hash { border: 0; background: none; color: var(--dim); cursor: pointer; font: inherit; padding: .1rem .2rem }
.hash.on { color: var(--ink); box-shadow: inset 0 -2px 0 var(--gold) }
.hash em { font-style: normal; font-size: .72em; opacity: .65; margin-left: .2rem }
.seek { flex: 1 0 100%; min-width: 0; margin-top: .3rem; border: 1px solid #c6bda7; background: #fffaf096; color: var(--ink); padding: .34rem .55rem; font: inherit; font-size: .85rem }
.rows { list-style: none; margin: 0; padding: 0; overflow: auto; flex: 1 }
.rows li { position: relative; padding: .55rem 3.8rem .55rem 0; border-bottom: 1px solid #d8d0bc88 }
.rows li:last-child { border-bottom: 0 }
.line { margin: 0; line-height: 1.5; font-size: .92rem }
.meta { margin: .18rem 0 0; font-size: .72rem; color: #8a8674; letter-spacing: .02em }
.rows .link { position: absolute; right: 2.6rem; top: .6rem; border: 0; background: none; color: #a4553f; cursor: pointer; font: inherit; font-size: .78rem }
.rows .link.del { right: .55rem }
.sea { flex: 1; min-height: 0; width: 100%; border: 1px solid #2a2f3d; background: #05060b }
.chronicle { flex: 1; min-height: 0; overflow: auto; padding: .2rem .3rem 1rem; border-left: 1px solid #c3b696; margin-left: .4rem }
.chronicle-lead { margin: 0 0 .9rem 1rem; font-size: .8rem; color: #7a6c50; line-height: 1.6 }
.chrono-day { position: relative; margin: 0 0 1rem .85rem }
.chrono-day::before { content: ''; position: absolute; left: -.95rem; top: .35rem; width: .5rem; height: .5rem; border-radius: 50%; background: #ad925d }
.chrono-date { margin: 0 0 .35rem; font-family: var(--serif); color: #6f5a37; font-size: .85rem }
.chrono-date em { margin-left: .5rem; font-style: normal; font-size: .72rem; color: #9a8460 }
.chrono-items { display: grid; gap: .3rem }
.chrono-item { display: grid; grid-template-columns: 4.2rem 1fr auto; align-items: baseline; gap: .5rem; padding: .3rem .5rem; background: #f5eedd99; border-radius: .3rem; font-size: .78rem; line-height: 1.5 }
.chrono-slot { font-size: .7rem; color: #8a7a5e }
.chrono-text { color: #453a28; overflow-wrap: anywhere }
.chrono-dots { display: inline-flex; gap: 2px }
.chrono-dots i { width: 5px; height: 5px; border-radius: 50%; border: 1px solid #b9a877 }
.chrono-dots i.on { background: #a4553f; border-color: #a4553f }
.chrono-item.tier-t3 { border-left: 2px solid #a4553f }
.chrono-item.tier-t2 { border-left: 2px solid #ad925d }
.chrono-item.tier-t1 { border-left: 2px solid #7f9e83 }
.chrono-item.tier-t0 { border-left: 2px solid #b9a877 }
.weekly { flex: 1; min-height: 0; overflow: auto; padding: .2rem .3rem 1rem }
.weekly-bar { display: flex; align-items: center; gap: .6rem; margin-bottom: .8rem; font-size: .8rem; color: #7a6c50 }
.weekly-bar .link { margin-left: auto; cursor: pointer; border: 0; background: none; color: #a4553f; font: inherit; font-size: .78rem }
.weekly-bar .link:disabled { opacity: .5; cursor: default }
.weekly-card { padding: .9rem 1rem; background: #f5eedd; border: 1px solid #d7cab0; border-radius: .4rem }
.weekly-kicker { margin: 0 0 .5rem; font-family: var(--serif); font-size: .78rem; color: #8a7550 }
.weekly-summary { margin: 0; font-size: .92rem; line-height: 1.85; color: #433826 }
.weekly-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: .5rem; margin-top: .8rem }
.weekly-stat { text-align: center; padding: .6rem .2rem; border: 1px solid #d8d0bc88; border-radius: .35rem }
.weekly-stat b { display: block; font-family: var(--serif); font-size: 1.25rem; color: #7a5f33 }
.weekly-stat span { font-size: .7rem; color: #8a7a5e }
.weekly-lead { margin-top: .7rem; padding: .55rem .8rem; font-size: .8rem; color: #6f5a37; background: #f8f1de; border-left: 2px solid #ad925d }
.moments { flex: 1; min-height: 0; overflow: auto; padding: .2rem .3rem 1rem }
.moment-chapter { margin-bottom: 1.1rem }
.moment-head { display: flex; align-items: baseline; gap: .5rem; font-family: var(--serif); font-size: .92rem; color: #6f5a37; padding-bottom: .35rem; border-bottom: 1px solid #d8d0bc88 }
.moment-head em { font-style: normal; font-size: .75rem; color: #a4553f }
.moment-head i { margin-left: auto; font-style: normal; font-size: .7rem; color: #9a8460 }
.moment-cards { display: grid; grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); gap: .5rem; margin-top: .55rem }
.moment-card { padding: .6rem .7rem; background: #f8f1de; border: 1px solid #d7cab0; border-radius: .35rem }
.moment-card p { margin: .35rem 0 0; font-size: .8rem; line-height: 1.65; color: #453a28; overflow-wrap: anywhere }
.moment-tag { font-size: .68rem; color: #9a8460 }
.diary-box { margin-top: .7rem; padding: .7rem .9rem; background: #eef2ea; border: 1px solid #c2cfc0; border-radius: .4rem }
.diary-head { display: flex; align-items: center; justify-content: space-between; font-family: var(--serif); color: #4a6a58; font-size: .88rem }
.diary-head .link { cursor: pointer; border: 0; background: none; color: #3c6457; font: inherit; font-size: .78rem; border-bottom: 1px dotted #7a9a88 }
.diary-head .link:disabled { opacity: .5; cursor: default }
.diary-text { margin: .5rem 0 .3rem; font-size: .85rem; line-height: 1.8; color: #35483d }
.diary-note { margin: 0; font-size: .68rem; color: #8a9a8c }
.sheet { position: absolute; left: 1.2rem; right: 1.2rem; bottom: 1rem; padding: .9rem 1rem; display: grid; gap: .5rem;
         background: #fbf7ec; border: 1px solid var(--line); box-shadow: 0 -10px 26px #3f3a2c2e }
.sheet .tip { margin: 0; font-size: .78rem; color: #8a8674 }
.sheet textarea { width: 100%; resize: vertical; border: 1px solid #c6bda7; background: #fffaf0; color: var(--ink);
                  padding: .5rem .6rem; font: inherit; font-size: .9rem; line-height: 1.55 }
.sheet .imp { display: flex; align-items: center; gap: .5rem; font-size: .78rem; color: #8a8674 }
.sheet .imp input { flex: 1 }
.sheet .acts { display: flex; gap: .5rem }
.foot { display: flex; align-items: center; gap: .6rem; padding-top: .5rem; border-top: 1px solid var(--line) }

/* ===================================================================
   手账质感重设（覆盖上面的旧样式；只加不改，便于回退）
   纸/墨/朱砂/苔绿/金 五色系统：让这本记忆抽屉像一册可翻检的手账
   =================================================================== */
/* —— 记忆年表：年轮式时间轴 —— */
.chronicle{border-left:0;margin-left:.2rem}
.chrono-day{margin-left:1.15rem;padding-left:.2rem}
/* 轴线的年轮圈：日期节点是一枚带双环的图钉 */
.chrono-day::before{left:-1.45rem;top:.3rem;width:.72rem;height:.72rem;background:#f4ecd8;border:2px solid #a4553f;box-shadow:0 0 0 2px #f4ecd8,0 0 0 3px #c9b48f}
.chrono-day::after{content:'';position:absolute;left:-1.06rem;top:.59rem;width:.22rem;height:.22rem;border-radius:50%;background:#a4553f}
.chrono-date{font-size:.9rem;color:#6a5232;letter-spacing:.02em}
.chrono-date em{border-radius:999px;background:#e9dec4;padding:.02rem .45rem;font-size:.68rem;color:#8a6f4d}
.chrono-item{border-radius:.4rem;background:linear-gradient(180deg,#fbf5e5,#f5ecd7);border-top:1px solid #fff;box-shadow:0 1px 2px #7a6a4a18}
/* 想起次数：小圆点改成火花（点亮时带光晕） */
.chrono-dots i{border-color:#c9b48f;background:#efe4cc}
.chrono-dots i.on{background:#a4553f;border-color:#a4553f;box-shadow:0 0 0 2px #a4553f2b,0 0 5px #a4553f80}
.chrono-item.tier-t3{border-left:3px solid #a4553f;background:linear-gradient(90deg,#f5e6d6,#fbf5e5 40%)}
.chrono-item.tier-t2{border-left:3px solid #b08a4a}
.chrono-item.tier-t1{border-left:3px solid #5d7a63}
.chrono-item.tier-t0{border-left:3px solid #b9a877;opacity:.82}

/* —— 陪伴周报：信件 + 邮票数字卡 —— */
.weekly-card{position:relative;background:linear-gradient(180deg,#fbf5e6,#f3e9d2);border:1px solid #d7c9ab;border-radius:.2rem;box-shadow:0 1px 0 #fff inset,0 2px 6px #7a6a4a14}
.weekly-card::before{content:'';position:absolute;inset:.28rem;border:1px solid #c9b48f66;border-radius:.1rem;pointer-events:none}
.weekly-summary{color:#413521;line-height:1.95}
.weekly-grid{gap:.55rem}
.weekly-stat{position:relative;border:1px solid #d7c9ab;border-radius:.15rem;background:#fbf5e6;padding:.7rem .2rem .5rem;box-shadow:0 1px 3px #7a6a4a18}
.weekly-stat::after{content:'';position:absolute;inset:3px;border:1px dotted #c9b48f88;border-radius:.1rem;pointer-events:none}
.ws-ico{display:block;font-style:normal;font-size:.85rem;color:#a4553f;opacity:.75;line-height:1;margin-bottom:.1rem}
.weekly-stat b{font-size:1.4rem;color:#7a5a2e}
/* 最挂心的一句：信纸引用，带大引号 */
.weekly-lead{position:relative;margin-top:.85rem;padding:.7rem .9rem .65rem 2.3rem;background:#fbf5e6;border:1px solid #d7c9ab;border-radius:.2rem;box-shadow:0 2px 6px #7a6a4a14;color:#5a4529;font-size:.86rem;line-height:1.7}
.lead-mark{position:absolute;left:.55rem;top:.1rem;font:3rem/1 Georgia,serif;color:#c9a86e;opacity:.55}
.lead-body{display:block}
.lead-body em{display:block;font-style:normal;font-size:.68rem;letter-spacing:.14em;color:#a4553f;margin-bottom:.15rem}

/* —— 关系事件册：五主题 icon + 拍立得卡片 —— */
.moment-icon{display:inline-grid;place-items:center;width:1.55rem;height:1.55rem;border-radius:50%;background:#efe2c6;border:1px solid #c9b48f;color:#a4553f;font-size:.95rem;box-shadow:inset 0 0 0 2px #f7efdb}
.moment-icon[data-ch="together"]{color:#3c6457;background:#e4ece3;border-color:#a9bda7}
.moment-icon[data-ch="routine"]{color:#9a6a2e;background:#f2e6cc;border-color:#cbb183}
.moment-icon[data-ch="affection"]{color:#a4553f;background:#f4e0d8;border-color:#cfa693}
.moment-icon[data-ch="feelings"]{color:#6a5a8a;background:#e9e3f1;border-color:#b7a9cc}
.moment-head{border-bottom:1px solid #c9b48f88;padding-bottom:.4rem}
.moment-title{font-size:.98rem;color:#5a4529}
.moment-title em{font-style:normal;font-family:Georgia,serif;font-size:.72rem;color:#b08a4a;margin-left:.4rem;letter-spacing:.06em}
.moment-cards{gap:.6rem}
.moment-card{position:relative;background:#fdf9ee;border:1px solid #d7c9ab;border-radius:.12rem;padding:.75rem .7rem .5rem;box-shadow:0 2px 5px #7a6a4a20,0 0 0 3px #fdf9ee inset;transform:rotate(calc((var(--card-i,0) - 1.5) * .35deg))}
.moment-corner{position:absolute;right:.3rem;top:.3rem;width:.45rem;height:.45rem;border-top:1px solid #c9b48f;border-right:1px solid #c9b48f}
.moment-card p{font-family:var(--serif);font-size:.84rem;color:#433726;line-height:1.65}
.moment-tag{color:#a4553f;font-size:.68rem}

/* —— 语音日记：信纸 + 波形播放器 —— */
.diary-box{background:linear-gradient(180deg,#f3f5ec,#eaefe4);border:1px solid #c2cfc0;border-radius:.2rem;position:relative}
.diary-box::before{content:'';position:absolute;inset:.3rem;border:1px solid #c2cfc077;pointer-events:none}
.diary-quill{font-style:normal;color:#5d7a63;margin-right:.15rem}
.diary-head{font-size:.95rem;color:#3e5c4b}
.diary-play{display:inline-flex;align-items:center;gap:.35rem;cursor:pointer;border:1px solid #7a9a88;border-radius:999px;background:#f7faf4;color:#3c6457;font:inherit;font-size:.74rem;padding:.22rem .7rem .22rem .5rem;transition:background .2s}
.diary-play:hover{background:#e4efe0}
.diary-play:disabled{opacity:.55;cursor:default}
.dp-ico{display:grid;place-items:center;width:1.05rem;height:1.05rem;border-radius:50%;background:#5d7a63;color:#fff;font-size:.55rem;font-style:normal}
.diary-wave{display:flex;align-items:center;gap:2px;height:1.5rem;margin:.4rem 0 .15rem;overflow:hidden}
.diary-wave i{flex:1;max-width:3px;height:7px;border-radius:2px;background:#8aa793;opacity:.5;transform-origin:center}
.diary-wave i:nth-child(4n+1){height:5px}.diary-wave i:nth-child(4n+2){height:12px}
.diary-wave i:nth-child(4n+3){height:8px}.diary-wave i:nth-child(5n){height:14px}
.diary-box.playing .diary-wave i{animation:wave .9s ease-in-out infinite alternate;animation-delay:calc(var(--n) * -40ms);background:#5d7a63;opacity:.9}
@keyframes wave{from{transform:scaleY(.5)}to{transform:scaleY(1.35)}}
.diary-text{font-family:var(--serif);color:#35483d;font-size:.9rem;line-height:1.85}
.diary-note{color:#8a9a8c}
</style>
