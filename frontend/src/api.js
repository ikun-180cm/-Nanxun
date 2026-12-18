// 南熏集 · 后端接入层
// 所有请求都走同源前缀 /api：开发态由 vite.config.js 代理到本机 8000，
// 打包成 Electron 后由主进程托管 dist 并转发同一前缀，前端代码里不出现端口号。

const BASE = '/api'
const TOKEN_KEY = 'nanxun.token'

// 已经登录过的人：进应用时先把令牌补一份到旧记忆海认的键上，
// 否则那张 3D 页拿到的是空令牌（它不认 nanxun.token）。
try {
  const _t = localStorage.getItem(TOKEN_KEY)
  if (_t && !localStorage.getItem('token')) localStorage.setItem('token', _t)
} catch { /* 隐私模式下忽略 */ }

export function getToken() {
  try { return localStorage.getItem(TOKEN_KEY) || '' } catch { return '' }
}

export function clearToken() { setToken('') }
export function setToken(token) {
  try {
    if (token) localStorage.setItem(TOKEN_KEY, token)
    else localStorage.removeItem(TOKEN_KEY)
  } catch { /* 隐私模式下忽略 */ }
  // 记忆海（旧系统的 3D 页）只认这几个键名，登录时顺手镜像一份，
  // 这样那张页面不用改代码也能带着令牌去要数据。
  try {
    if (token) localStorage.setItem('token', token)
    else localStorage.removeItem('token')
  } catch { /* 隐私模式下忽略 */ }
}

// 开发态允许用 ?token= 注入令牌，方便自动化截图与回归；正式构建里这段会被摇掉。
if (import.meta.env.DEV) {
  const injected = new URLSearchParams(location.search).get('token')
  if (injected) setToken(injected)
}

export function isLoggedIn() {
  return !!getToken()
}

class ApiError extends Error {
  constructor(status, message, detail) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.detail = detail
  }
}

async function request(path, { method = 'GET', body, headers = {}, timeout = 30000 } = {}) {
  const ctrl = new AbortController()
  const timer = setTimeout(() => ctrl.abort(), timeout)
  const token = getToken()
  const finalHeaders = { ...headers }
  if (token) finalHeaders.Authorization = `Bearer ${token}`
  let payload = body
  if (body && !(body instanceof FormData)) {
    finalHeaders['Content-Type'] = 'application/json'
    payload = JSON.stringify(body)
  }
  try {
    const res = await fetch(BASE + path, {
      method,
      headers: finalHeaders,
      body: payload,
      signal: ctrl.signal,
    })
    const text = await res.text()
    let data = null
    if (text) {
      try { data = JSON.parse(text) } catch { data = text }
    }
    if (!res.ok) {
      if (res.status === 401) setToken('')
      const msg = (data && (data.detail || data.message)) || `请求失败（${res.status}）`
      throw new ApiError(res.status, typeof msg === 'string' ? msg : JSON.stringify(msg), data)
    }
    return data
  } catch (err) {
    if (err.name === 'AbortError') throw new ApiError(0, '请求超时，后端可能没起来')
    throw err
  } finally {
    clearTimeout(timer)
  }
}

/* ---------- 用户 ---------- */

export async function health() {
  return request('/health', { timeout: 5000 })
}

/* 通话预热进度：running 时聊天/传音先等一下，其余功能照常。
   后端在冷启动后台预热情绪/记忆/大模型/TTS，实测合计约 70 秒。 */
export async function warmupStatus() {
  return request('/health/warmup', { timeout: 5000 })
}

export async function register(username, password, nickname = '', question = '', answer = '', gender = 'female') {
  const data = await request('/user/register', {
    method: 'POST',
    body: { username, password, nickname, question, answer, gender },
  })
  if (data && data.token) setToken(data.token)
  return data
}

/** 自助重置密码：设过安全问答用问答，老账号可用原密码兜底。 */
export async function resetPassword(payload) {
  return request('/user/reset-password', { method: 'POST', body: payload })
}

export async function login(username, password) {
  const data = await request('/user/login', {
    method: 'POST',
    body: { username, password },
  })
  if (data && data.token) setToken(data.token)
  return data
}

export function logout() {
  setToken('')
}

export async function me() {
  return request('/user/me')
}

/* ---------- 人格（书里的“书虫”） ---------- */

export async function listPersonas() {
  const data = await request('/persona/personas')
  return Array.isArray(data) ? data : (data.items || [])
}

export async function createPersona({ name, relation = 'friend', gender = '', mode = 'blank', custom_prompt = '' }) {
  return request('/persona/personas', {
    method: 'POST',
    body: { name, relation, gender, mode, custom_prompt },
  })
}

export async function activatePersona(personaId) {
  return request(`/persona/personas/${personaId}/activate`, { method: 'POST', body: {} })
}

export async function trashPersonas() {
  return request('/persona/personas/trash')
}

/** 软删除：进回收站，三天内可恢复。 */
export async function deletePersona(personaId) {
  return request(`/persona/personas/${personaId}`, { method: 'DELETE' })
}

export async function restorePersona(personaId) {
  return request(`/persona/personas/${personaId}/restore`, { method: 'POST', body: {} })
}

/* ---------- 桌宠（书虫） ---------- */

/** 返回 { kind, source, player_ready, url, character }；url 是同源路径，可直接塞 iframe。 */
export async function deskpetStatus(personaId) {
  const q = personaId ? `?persona_id=${personaId}` : ''
  return request('/deskpet/status' + q)
}

/* ---------- 会话与消息 ---------- */

export async function listConversations(personaId) {
  const q = personaId ? `?persona_id=${personaId}` : ''
  const data = await request('/chat/conversations' + q)
  return Array.isArray(data) ? data : (data.items || [])
}

export async function openConversation(personaId) {
  const data = await request('/chat/conversations', {
    method: 'POST',
    body: { persona_id: personaId },
  })
  return data
}

export async function loadMessages(conversationId, limit = 100, afterId = 0) {
  const q = afterId ? `?after_id=${afterId}` : `?limit=${limit}`
  const data = await request(`/chat/conversations/${conversationId}/messages${q}`)
  return Array.isArray(data) ? data : (data.items || [])
}

/**
 * 发一句话。
 * @returns {{reply:string,bubbles:string[],failed:boolean,failed_error:string,reply_is_voice:boolean}}
 */
export async function sendMessage(conversationId, text, timeout = 120000) {
  return request('/chat/send', {
    method: 'POST',
    body: { text, conversation_id: conversationId },
    timeout,
  })
}

/** 语音条：一条消息最多一段音频，返回 audio 字段可直接塞进 <audio src>
 *
 * 必须把令牌挂成查询参数：<audio src> 不能自定义请求头，后端
 * get_audio 用的是 current_user_flexible，只认 header 或 ?token=。
 * 少了这一段，播放器只会显示 0:00 / 0:00 且完全没有声音。
 */
export function audioUrl(name) {
  const token = getToken()
  const tail = token ? `?token=${encodeURIComponent(token)}` : ''
  return `${BASE}/chat/audio/${encodeURIComponent(name)}${tail}`
}

/**
 * 按当前生效的语音参数合成一句，直接返回**可流式播放的 URL**。
 *
 * 与 speakUrl() 的区别：那个是先 fetch 成 blob 再 createObjectURL，适合
 * 需要立刻拿到 Blob 的场景（通话里做预取）；这里给 <audio src> 用，
 * 浏览器自己拉流、自己处理时长与 seek，点击播放也走原生手势，不会被
 * autoplay 策略拦。
 */
export function speakStreamUrl(text) {
  const token = getToken()
  const q = `text=${encodeURIComponent(text)}`
  const t = token ? `&token=${encodeURIComponent(token)}` : ''
  return `${BASE}/tts/current-speak?${q}${t}`
}

/** 语音合成的「实际引擎」状态：设置页用来实时显示，不是下拉框里选的那个。 */
export async function ttsEngineStatus() {
  return request('/tts/engine-status')
}

/**
 * 按「当前生效的语音参数」合成一句，返回可播放的 blob URL。
 *
 * 为什么要单独留这个口子：一次回复常常拆成两三口气泡，后端只给第一口
 * 配了音频（省首响时间），后面的气泡就得前端补合成，否则第二句就是哑的。
 */
export async function speakUrl(text, personaId) {
  const token = getToken()
  const pid = personaId ? `&persona_id=${encodeURIComponent(personaId)}` : ''
  const r = await fetch(`${BASE}/tts/current-speak?text=${encodeURIComponent(text)}${pid}`, {
    headers: token ? { Authorization: `Bearer ${token}` } : {},
  })
  if (!r.ok) throw new Error(`语音合成失败（${r.status}）`)
  return URL.createObjectURL(await r.blob())
}

/* ---------- 设置（第二章「调校声息」） ---------- */

/** 一次拿全：{llm:{current,items}, speech:{current,items}, plugins:{items,hooks}} */
export async function providers() {
  return request('/providers')
}

/** 密钥表：{items:[{field,env,label,hint,configured,tail,value}]}；value 只回显非密钥项 */
export async function providerKeys() {
  return request('/providers/keys')
}

/** values 形如 {llm_api_key:'sk-…', llm_model:'deepseek-flash'}；空串表示「不改」 */
export async function saveProviderKeys(values) {
  return request('/providers/keys', { method: 'POST', body: { values } })
}

export async function testProviderKeys() {
  return request('/providers/keys/test', { method: 'POST', body: {} })
}

export async function pickLlm(id) {
  return request('/providers/llm', { method: 'POST', body: { id } })
}

export async function pickSpeech(id) {
  return request('/providers/speech', { method: 'POST', body: { id } })
}

export async function voiceRate() {
  return request('/providers/voice')
}

export async function setVoiceRate(rate) {
  return request('/providers/voice', { method: 'POST', body: { rate } })
}

export async function togglePlugin(id, enabled) {
  return request(`/providers/plugins/${encodeURIComponent(id)}/toggle`, {
    method: 'POST',
    body: { enabled },
  })
}

/** 干净卸载一个 MOD：删目录 + 清启用状态 + 重新扫描。 */
export async function uninstallPlugin(id) {
  return request(`/providers/plugins/${encodeURIComponent(id)}`, { method: 'DELETE' })
}

/** 分发/模型管理：查状态、触发下载、看进度、GPU 检测 */
export function setupStatus() { return request('/setup/status') }
export function setupGpu() { return request('/setup/gpu') }
export function setupProgress() { return request('/setup/progress') }
export function setupDownload(tier = 'core') {
  return request('/setup/download', { method: 'POST', body: { tier } })
}

export async function selfcheckPlugins() {
  return request('/providers/plugins/selfcheck')
}

export async function reloadPlugins() {
  return request('/providers/plugins/reload', { method: 'POST', body: {} })
}

/** 上传 MOD 压缩包（zip）。后端解到 plugins/ 并重新扫描。 */
export async function installPlugin(file) {
  const fd = new FormData()
  fd.append('file', file)
  const headers = {}
  const tk = getToken()
  if (tk) headers.Authorization = `Bearer ${tk}`
  const res = await fetch(`${BASE}/providers/plugins/install`, {
    method: 'POST',
    headers,
    body: fd,
  })
  if (!res.ok) throw new Error((await res.text()) || `上传失败 ${res.status}`)
  return res.json()
}

export async function ttsVoices(params = '') {
  return request('/tts/voices' + params)
}

export async function asrStatus() {
  return request('/asr/status')
}

export async function memoryStats(personaId) {
  return request(`/memory/v3/stats?persona_id=${personaId}`)
}

export async function memoryGraph(personaId) {
  return request(`/memory/graph?persona_id=${personaId}`)
}

export async function weeklyReport(personaId, days = 7) {
  return request(`/report/weekly?persona_id=${personaId}&days=${days}`)
}

export async function relationshipMoments(personaId) {
  return request(`/report/moments?persona_id=${personaId}`)
}

export async function diaryText(personaId) {
  return request(`/report/diary?persona_id=${personaId}`)
}

export async function memoryExport(personaId) {
  return request(`/memory/v3/export?persona_id=${personaId}`)
}

export async function deleteMemoryItem(itemId) {
  return request(`/memory/items/${itemId}`, { method: 'DELETE' })
}

export async function updateMemoryItem(itemId, body) {
  return request(`/memory/items/${itemId}`, { method: 'PATCH', body })
}

export async function listFacts(personaId, limit = 200) {
  return request(`/persona/personas/${personaId}/facts?limit=${limit}`)
}

export async function deleteFact(personaId, factId) {
  return request(`/persona/personas/${personaId}/facts/${factId}`, { method: 'DELETE' })
}

export async function listExamples(personaId, limit = 200) {
  return request(`/persona/personas/${personaId}/examples?limit=${limit}`)
}

export async function listTrash() {
  const data = await request('/persona/personas/trash')
  return Array.isArray(data) ? data : (data.items || [])
}

export async function purgePersona(personaId) {
  return request(`/persona/personas/${personaId}/permanent`, { method: 'DELETE' })
}

export async function emotionDashboard(days = 14) {
  return request(`/emotion/dashboard?days=${days}`)
}

export async function personaKb(personaId) {
  return request(`/persona/personas/${personaId}/kb`)
}

export async function rebuildKb(personaId) {
  return request(`/persona/personas/${personaId}/kb/rebuild`, { method: 'POST', timeout: 180000 })
}

export async function proactiveStatus() {
  return request('/proactive/status')
}

export async function proactiveConfig(personaId) {
  return request(`/proactive/config?persona_id=${personaId}`)
}

export async function saveProactiveConfig(payload) {
  return request('/proactive/config', { method: 'POST', body: payload })
}

export async function deskpetConfig(payload) {
  return request('/deskpet/config', { method: 'POST', body: payload })
}

export async function characters() {
  return request('/deskpet/characters')
}

export async function scanCharacters() {
  return request('/deskpet/characters/scan', { method: 'POST', body: {} })
}

/* ---------- 通话（千里传音） ---------- */

/**
 * 上传一段录音，按 SSE 收 asr / bubble / audio / done。
 * @returns {Promise<{asr:string,bubbles:string[],audios:string[],error:string}>}
 */
export async function callStream(blob, conversationId, onEvent) {
  const fd = new FormData()
  fd.append('file', blob, 'turn.webm')
  if (conversationId) fd.append('conversation_id', String(conversationId))
  const token = getToken()
  const res = await fetch(`${BASE}/chat/call-stream`, {
    method: 'POST',
    headers: token ? { Authorization: `Bearer ${token}` } : {},
    body: fd,
  })
  if (!res.ok || !res.body) {
    let msg = `呼叫失败（${res.status}）`
    try { const d = await res.json(); if (d?.detail) msg = d.detail } catch { /* 非 JSON */ }
    throw new ApiError(res.status, msg)
  }
  const out = { asr: '', bubbles: [], audios: [], error: '' }
  const reader = res.body.getReader()
  const dec = new TextDecoder()
  let buf = ''
  const take = (chunk) => {
    let ev = ''
    let data = ''
    for (const line of chunk.split('\n')) {
      if (line.startsWith('event:')) ev = line.slice(6).trim()
      else if (line.startsWith('data:')) data += line.slice(5).trim()
    }
    if (!data) return
    let obj = null
    try { obj = JSON.parse(data) } catch { return }
    try { onEvent && onEvent(ev, obj) } catch { /* 回调出错不影响收流 */ }
    if (ev === 'asr') out.asr = obj.text || ''
    else if (ev === 'bubble') out.bubbles.push(obj.text || '')
    else if (ev === 'audio') out.audios.push(obj.data)
    else if (ev === 'audio_error' || ev === 'error') out.error = obj.message || ''
  }
  for (;;) {
    const { value, done } = await reader.read()
    if (done) break
    buf += dec.decode(value, { stream: true })
    let i
    while ((i = buf.indexOf('\n\n')) >= 0) {
      take(buf.slice(0, i))
      buf = buf.slice(i + 2)
    }
  }
  if (buf.trim()) take(buf)
  return out
}

/** 上传一条语音消息：后端会转写并按设置决定回文字还是语音。 */
export async function sendVoice(conversationId, blob, filename = 'note.webm') {
  const fd = new FormData()
  fd.append('file', blob, filename)
  fd.append('conversation_id', String(conversationId))
  return request('/chat/voice', { method: 'POST', body: fd, timeout: 120000 })
}

/** 没有现成会话时，先建一个再发。 */
export async function sendToPersona(personaId, text) {
  const list = await listConversations(personaId)
  const conv = list[0] || (await openConversation(personaId))
  return sendMessage(conv.id, text)
}

/* ---------- 人格档案 ---------- */

export async function personaDetail(personaId) {
  return request(`/persona/personas/${personaId}`)
}

export async function patchPersona(personaId, body) {
  return request(`/persona/personas/${personaId}`, { method: 'PATCH', body })
}

export async function profileOf(personaId) {
  return request(`/personas/${personaId}/profile`)
}

export async function promptOf(personaId) {
  return request(`/personas/${personaId}/prompt`)
}

export async function deleteConversation(conversationId) {
  return request(`/chat/conversations/${conversationId}`, { method: 'DELETE' })
}

/** 给一条语音消息合成音频（旧 chat.vue 的 makeVoice），返回 {audio, duration}。 */
export async function makeVoice(messageId) {
  return request(`/chat/voice/${messageId}`, { method: 'POST', timeout: 180000 })
}

/** 后端算出来的「这个点 ta 在干嘛」，头部状态用。 */
export async function presence(personaId) {
  return request(`/persona/personas/${personaId}/presence`)
}

/* ---------- 微信采集（第三章向导） ---------- */

export async function captureStatus() {
  return request('/capture/status')
}

export async function captureStart(payload) {
  // 后端 POST /capture/jobs 返回 {job:{id,…}}；这里直接给 job，调用方拿 id 就能轮询。
  const r = await request('/capture/jobs', { method: 'POST', body: payload })
  return r?.job || r
}

export async function captureJob(jobId) {
  const r = await request(`/capture/jobs/${jobId}`)
  return r?.job || r
}

export async function captureConfirm(jobId, skip = false) {
  const r = await request(`/capture/jobs/${jobId}/confirm`, { method: 'POST', body: { skip } })
  return r?.job || r
}

export async function captureText(jobId) {
  return request(`/capture/jobs/${jobId}/text`)
}

export async function saveCaptureText(jobId, text) {
  return request(`/capture/jobs/${jobId}/text`, { method: 'POST', body: { text } })
}

export async function captureSubmit(jobId, payload = {}) {
  return request(`/capture/jobs/${jobId}/submit`, { method: 'POST', body: payload })
}

export async function captureCancel(jobId) {
  return request(`/capture/jobs/${jobId}/cancel`, { method: 'POST', body: {} })
}

export async function captureClear(jobId) {
  return request('/capture/clear', { method: 'POST', body: { job_ids: [jobId], mode: 'shots' } })
}

/** 会话标题区截图：<img> 带不了 Authorization，这里取成 blob URL。 */
export async function captureHeader(jobId) {
  const token = getToken()
  const r = await fetch(`${BASE}/capture/jobs/${jobId}/header`, {
    headers: token ? { Authorization: `Bearer ${token}` } : {},
  })
  if (!r.ok) throw new Error(`标题截图还没生成（${r.status}）`)
  return URL.createObjectURL(await r.blob())
}

/* ---------- 导入与蒸馏 ---------- */

export async function importJobs(limit = 20) {
  const d = await request(`/import/jobs?limit=${limit}`)
  return Array.isArray(d) ? d : (d.items || [])
}

export async function importJob(jobId) {
  return request(`/import/jobs/${jobId}`)
}

export async function importDistill(jobId) {
  return request(`/import/jobs/${jobId}/distill`, { method: 'POST', body: {} })
}

export async function importRetry(jobId) {
  return request(`/import/jobs/${jobId}/retry`, { method: 'POST', body: {} })
}

/** 直接贴文本建导入任务：{text, persona_id?, fmt?} */
export async function importText(payload) {
  return request('/import/jobs/text', { method: 'POST', body: payload })
}

/* ---------- 语音配置与克隆 ---------- */

export async function voiceConfigs() {
  return request('/voice/configs')
}

export async function currentVoice(personaId) {
  const q = personaId ? `?persona_id=${encodeURIComponent(personaId)}` : ''
  return request(`/voice/current${q}`)
}

/** 改当前音色配置（语速 / 音高 / 性别 / 角色强度） */
export async function updateVoiceConfig(configId, patch) {
  return request(`/voice/configs/${encodeURIComponent(configId)}`, { method: 'PUT', body: patch })
}

export async function cloneUpload(file, personaId) {
  const fd = new FormData()
  if (personaId) fd.append('persona_id', String(personaId))
  fd.append('file', file, file.name || 'ref.wav')
  return request('/voice/clone/upload', { method: 'POST', body: fd, timeout: 300000 })
}

export async function cloneJob(jobId) {
  return request(`/voice/clone/jobs/${encodeURIComponent(jobId)}`)
}

export async function cloneReference(jobId, payload) {
  return request(`/voice/clone/jobs/${encodeURIComponent(jobId)}/reference`, { method: 'POST', body: payload, timeout: 60000 })
}

export async function clonePreview(jobId, text) {
  return request(`/voice/clone/jobs/${encodeURIComponent(jobId)}/preview`, { method: 'POST', body: { text: text || '' }, timeout: 300000 })
}

export async function cloneSave(jobId, payload) {
  return request(`/voice/clone/jobs/${encodeURIComponent(jobId)}/save`, { method: 'POST', body: payload, timeout: 60000 })
}

export async function cloneJobs() {
  return request('/voice/clone/jobs')
}

export function cloneFileUrl(jobId, name) {
  const token = getToken()
  const tail = token ? `?token=${encodeURIComponent(token)}` : ''
  return `/api/voice/clone/jobs/${encodeURIComponent(jobId)}/file/${encodeURIComponent(name)}${tail}`
}


// —— 账号 ——
export async function deleteAccount() {
  return request('/user/me', { method: 'DELETE', timeout: 60000 })
}

// —— 书虫形象：上传我的图 / 收录 .livliv ——
export async function deskpetImage(file, personaId = '') {
  const fd = new FormData()
  fd.append('file', file)
  const q = personaId ? `?persona_id=${encodeURIComponent(personaId)}` : ''
  return request(`/deskpet/image${q}`, { method: 'POST', body: fd, timeout: 120000 })
}

export async function deskpetImport(file) {
  const fd = new FormData()
  fd.append('file', file)
  return request('/deskpet/characters/import', { method: 'POST', body: fd, timeout: 180000 })
}

export { ApiError }