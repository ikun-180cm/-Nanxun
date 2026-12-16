<script setup>
import { ref, computed, onBeforeUnmount } from 'vue'
import { createPersona, captureStatus, captureStart, captureJob, captureText, saveCaptureText, captureSubmit, captureCancel, captureConfirm, captureHeader, importJob, importDistill } from './api'

const props = defineProps({
  personaId: { type: String, default: '' },
  name: { type: String, default: '' },
  relation: { type: String, default: 'friend' },
  gender: { type: String, default: 'female' },
})
const emit = defineEmits(['close', 'created', 'done', 'notice'])

const env = ref(null)
const stage = ref('start')
const contact = ref('')
const myNick = ref('')
const job = ref(null)
const jobId = ref('')
let distillAsked = false
const lines = ref('')
const log = ref([])
const err = ref('')
const imp = ref(null)
const header = ref('')
const resume = ref(null)
let timer = null

captureStatus().then((s) => {
  env.value = s
  const pid = String(props.personaId || '')
  const open = (s.jobs || []).find((j) =>
    ['select', 'confirm', 'capture', 'ocr', 'review'].includes(j.stage) &&
    j.status !== 'failed' &&
    (!pid || String(j.persona_id || '') === pid)   /* 上个同名人物已被删掉的不再提示 */
  )
  if (open) resume.value = open
}).catch(() => { env.value = null })

function stopPoll() { clearInterval(timer); timer = null }
function pushLog(s) { const list = String(s || '').split('\n').filter(Boolean); log.value = list.slice(-6) }

async function ensurePersona() {
  if (props.personaId) return props.personaId
  if (!props.name.trim()) throw new Error('先在「目标对象署名」里填一个名字，采集要挂在某个人物名下。')
  const p = await createPersona({ name: props.name.trim(), relation: props.relation || 'friend', gender: props.gender || 'female', mode: 'distill' })
  emit('created', String(p.id))
  return String(p.id)
}

async function start() {
  err.value = ''
  if (!contact.value.trim()) { err.value = '先填对方的微信昵称。'; return }
  stage.value = 'run'
  try {
    const pid = await ensurePersona()
    const created = await captureStart({ persona_id: Number(pid), contact: contact.value.trim(), my_nick: myNick.value.trim(), subject: props.name.trim() || contact.value.trim(), target_nick: contact.value.trim() })
    jobId.value = String(created.job_id || created.id || '')
    if (!jobId.value) throw new Error('后端没有返回采集任务号。')
    timer = setInterval(tick, 1500)
    tick()
  } catch (e) {
    stage.value = 'start'
    err.value = e.message || String(e)
  }
}

async function resumeJob() {
  if (!resume.value) return
  err.value = ''
  jobId.value = String(resume.value.id)
  contact.value = resume.value.target_nick || resume.value.contact || contact.value
  myNick.value = resume.value.my_nick || myNick.value
  stage.value = 'run'
  stopPoll()
  timer = setInterval(tick, 1500)
  tick()
}

async function tick() {  try {
    const j = await captureJob(jobId.value)
    job.value = j
    pushLog(j.message || j.log?.join('\n'))
    // 脚本先只做「搜索昵称 + 截标题」，停在 confirm 等用户认人；不认就直接重来。
    if (j.stage === 'confirm' && stage.value !== 'confirm') {
      stopPoll()
      stage.value = 'confirm'
      try { header.value = await captureHeader(jobId.value) } catch { header.value = '' }
      return
    }
    if (j.stage === 'review' || j.stage === 'done' || j.has_corpus) {
      stopPoll()
      const t = await captureText(jobId.value)
      lines.value = t.text || t || ''
      stage.value = 'review'
    }
    if (j.stage === 'error' || j.error) { stopPoll(); stage.value = 'start'; err.value = j.error || '采集失败。' }
  } catch (e) { stopPoll(); stage.value = 'start'; err.value = e.message || String(e) }
}

async function confirmContact(ok = true) {
  err.value = ''
  try {
    if (!ok) {
      await captureCancel(jobId.value)
      header.value = ''
      stage.value = 'start'
      jobId.value = ''
      return
    }
    await captureConfirm(jobId.value)
    stage.value = 'run'
    timer = setInterval(tick, 1500)
    tick()
  } catch (e) {
    err.value = e.message || String(e)
  }
}

async function submit() {
  stage.value = 'distill'
  err.value = ''
  try {
    await saveCaptureText(jobId.value, lines.value)
    const r = await captureSubmit(jobId.value)
    const ij = r.import_job_id || r.job_id || r.id
    const watchImport = async () => {
      const raw = await importJob(ij)
      const info = raw?.job || raw
      imp.value = info
      if (info.status === 'failed') {
        stopPoll()
        stage.value = 'review'
        err.value = info.error || '导入失败。'
        return
      }
      if (info.status !== 'done') {
        timer = setTimeout(watchImport, 1500)
        return
      }
      /* 文本导完只是第一步，还要真的蒸馏；不蒸馏就翻页会留下一个空档案。 */
      if (!distillAsked) {
        distillAsked = true
        try { await importDistill(ij) } catch (e) { err.value = e.message || String(e) }
        timer = setTimeout(watchImport, 1500)
        return
      }
      stopPoll()
      stage.value = 'done'
      emit('done', { text: lines.value, personaId: props.personaId || '', importJob: info })
    }
    if (ij) watchImport()
    else { stage.value = 'done'; emit('done', { text: lines.value, personaId: props.personaId || '' }) }
  } catch (e) { stage.value = 'review'; err.value = e.message || String(e) }
}

async function cancel() {
  stopPoll()
  if (jobId.value) { try { await captureCancel(jobId.value) } catch {} }
  emit('close')
}

const wxLabel = computed(() => {
  const v = env.value && env.value.wechat_login
  if (v === 'in') return '已登录'
  if (v === 'login') return '停在登录页'
  return env.value && env.value.wechat_running ? '没看到主窗口' : '没看到进程'
})
const wxReady = computed(() => !!(env.value && env.value.wechat_login === 'in'))
onBeforeUnmount(stopPoll)
</script>

<template>
  <div class="veil" @click.self="cancel">
    <section class="dialog cap">
      <button class="link close" @click="cancel">收起 ×</button>
      <p class="kicker">CAPTURE / 从微信采一份</p>
      <h3>沿着聊天，把往事捡回来</h3>

      <template v-if="stage==='start'">
        <p class="note">采集脚本会在本机操作微信：搜索昵称、截图、向上翻页。开始后请不要动鼠标和微信窗口。</p>
        <p class="note warn">开始前请先把微信主窗口打开、摆在桌面前台（最小化或被别的窗口挡住都行，但不能只留在托盘里）。</p>
        <p class="note" v-if="env">脚本 {{env.ready?'就绪':'未就绪'}}　·　文字识别 {{env.ocr_ready?'就绪':'未就绪'}}　·　微信 <b>{{wxLabel}}</b></p>
        <p class="note warn" v-if="env && env.wechat_login !== 'in'">先把电脑上的微信登录好：能看见左边的聊天列表，再回来点开始。现在点会因为「微信没登录」被系统拦下。</p>
        <p class="note" v-if="resume">上次没做完：<b>{{resume.target_nick || resume.contact}}</b>（{{resume.stage}} · {{resume.progress || 0}}%）
          <button class="link" @click="resumeJob">接着做那次</button>
        </p>
        <label>对方的微信昵称（必填）<input v-model="contact" placeholder="微信搜索框里能唯一定位的名字"></label>
        <label>我在 ta 那儿叫什么<input v-model="myNick" placeholder="ta 给你的备注，用来分清哪句是你说的"></label>
        <p class="note" v-if="!!err" role="status">{{err}}</p>
        <div class="actions"><button class="primary" :disabled="!wxReady" @click="start">{{ wxReady ? '开始采集' : '微信还没登录' }}</button><button class="secondary" @click="cancel">先不采</button></div>
      </template>

      <template v-else-if="stage==='confirm'">
        <p class="note">截到的会话是这个人吗？微信窗口先别动，确认后再让它自己翻页。</p>
        <img v-if="header" class="head" :src="header" alt="会话标题截图">
        <p class="note" v-else>标题截图还没生成，稍等一下。</p>
        <p class="note" v-if="!!err" role="status">{{err}}</p>
        <div class="actions"><button class="primary" @click="confirmContact(true)">是 ta，继续翻页</button><button class="secondary" @click="confirmContact(false)">不是 ta，重来</button></div>
      </template>

      <template v-else-if="stage==='run'">
        <p class="note">正在采集：{{job?.message || '正在定位联系人…'}}</p>
        <p class="note">进度 {{job?.progress ?? 0}}%　·　截图 {{job?.screenshots ?? 0}} 张</p>
        <pre class="log" v-if="log.length">{{log.join('\n')}}</pre>
        <div class="actions"><button class="secondary" @click="cancel">取消采集</button></div>
      </template>

      <template v-else-if="stage==='review'">
        <p class="note">采到 {{lines.split('\n').filter(Boolean).length}} 行。逐行可改，确认后再蒸馏。</p>
        <textarea v-model="lines" class="corpus" spellcheck="false"></textarea>
        <p class="note" v-if="!!err" role="status">{{err}}</p>
        <div class="actions"><button class="primary" @click="submit">保存并蒸馏</button><button class="secondary" @click="cancel">放弃这次采集</button></div>
      </template>

      <template v-else>
        <p class="note">{{stage==='done' ? '采集与蒸馏已完成。' : '正在蒸馏：抽事实、原话、说话风格…'}}</p>
        <div v-if="stage!=='done'" class="pbar"><i :style="{width:(imp?.progress||0)+'%'}"></i></div>
        <p class="note" v-if="stage!=='done'">阶段 {{imp?.stage || '排队'}}　·　{{imp?.progress ?? 0}}%</p>
        <p class="note" v-if="imp">消息 {{imp.parsed_messages ?? '—'}} 条　·　事实 {{imp.extracted_facts ?? '—'}} 条　·　原话 {{imp.extracted_examples ?? '—'}} 句　·　状态 {{imp.status}}</p>
        <pre class="log" v-if="log.length && stage!=='done'">{{log.join('\n')}}</pre>
        <div class="actions" v-if="stage==='done'"><button class="primary" @click="emit('close')">收好</button></div>
      </template>
    </section>
  </div>
</template>

<style scoped>
.cap{width:min(46rem,88vw);max-height:84vh;overflow:auto;position:relative}
.cap h3{font:600 1.5rem var(--serif);margin:.2rem 0 .7rem}
.close{position:absolute;right:1.4rem;top:1.1rem}
.log{margin:.6rem 0;padding:.6rem .7rem;background:#fffaf0a8;border-left:2px solid var(--line);font:400 .74rem/1.6 ui-monospace,Consolas,monospace;color:var(--dim);max-height:9rem;overflow:auto;white-space:pre-wrap}
.corpus{min-height:16rem;font:400 .84rem/1.7 ui-monospace,Consolas,monospace}
.pbar{height:.42rem;border-radius:99px;background:#e6dcc6;overflow:hidden;margin:.5rem 0 .3rem}
.pbar i{display:block;height:100%;background:linear-gradient(90deg,#5b7a6d,#8fa792);transition:width .4s}
.head{display:block;width:100%;max-height:9rem;object-fit:contain;object-position:left top;border:1px solid var(--line);background:#1c1c1c;margin:.5rem 0}
.note.warn{color:#8a5a2b}
</style>
