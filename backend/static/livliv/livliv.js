// LivLiv 角色库：把 player 运行时接进 RuiC-2D，21 个精选角色与本地工程并排浏览、直接开演。
// 角色素材由 LivLiv（livliv.ai）提供，非商业使用、须署名；播放器按包内 meta.watermark 绘制水印。
import { Player } from './vendor/livliv/index.js'

const $ = (id) => document.getElementById(id)
const stage = $('lv-stage'), canvas = $('lv-canvas'), poster = $('lv-poster'), frameEl = $('lv-frame')
const statusEl = $('lv-status'), listEl = $('lv-list'), countEl = $('lv-count'), filterEl = $('lv-filter')
const nameEl = $('lv-name'), subEl = $('lv-sub'), creditEl = document.querySelector('.lv-credit'), exprsEl = $('lv-exprs'), actsEl = $('lv-acts'), tray = $('lv-tray')

const BG_ORDER = ['transparent', 'dark', 'green', 'white']
const q = new URLSearchParams(location.search)
let bg = BG_ORDER.includes(q.get('bg')) ? q.get('bg') : 'transparent'
let characters = [], locals = [], current = null, player = null, mic = null, cam = null

/* ---------- 状态提示 ---------- */
function showStatus(text, isError = false) {
  statusEl.hidden = false
  statusEl.className = 'lv-status' + (isError ? ' error' : '')
  statusEl.replaceChildren()
  if (!isError) { const s = document.createElement('span'); s.className = 'lv-spinner'; statusEl.append(s) }
  const t = document.createElement('span'); t.textContent = text; statusEl.append(t)
}
const hideStatus = () => { statusEl.hidden = true }

/* ---------- 背景 ---------- */
function setBackground(v) {
  bg = v
  stage.className = 'lv-stage' + (v === 'transparent' ? '' : ' bg-' + v)
  if (frameEl && !frameEl.hidden) reloadFrame()
}

/* ---------- 列表 ---------- */
function renderList(keyword = '') {
  const kw = keyword.trim().toLowerCase()
  listEl.replaceChildren()
  const group = (title) => {
    const h = document.createElement('div'); h.className = 'lv-group'; h.textContent = title; listEl.append(h)
  }
  const match = (e) => !kw || e.name.toLowerCase().includes(kw) || (e.id || '').toLowerCase().includes(kw)
  const livliv = characters.filter(match), local = locals.filter(match)

  if (livliv.length) {
    group('LivLiv 精选 · ' + livliv.length)
    for (const e of livliv) listEl.append(charRow(e, '../characters/avatar/' + e.id + '.webp', e.id))
  }
  if (local.length) {
    group('本机工程 · ' + local.length)
    for (const e of local) listEl.append(charRow(e, '/cases/' + e.id + '.webp', 'RuiC-2D'))
  }
  if (!livliv.length && !local.length) {
    const empty = document.createElement('p'); empty.className = 'lv-empty'; empty.textContent = '没有匹配的角色'; listEl.append(empty)
  }
  countEl.textContent = characters.length + ' + ' + locals.length + ' 位'
  markActive()
}

function charRow(entry, src, small) {
  const b = document.createElement('button')
  b.className = 'lv-char'; b.type = 'button'; b.role = 'option'
  b.dataset.kind = entry.kind; b.dataset.id = entry.id
  const img = document.createElement('img'); img.src = src; img.alt = ''; img.loading = 'lazy'
  img.onerror = () => { img.style.visibility = 'hidden' }
  const meta = document.createElement('div'); meta.className = 'meta'
  const b1 = document.createElement('b'); b1.textContent = entry.name
  const b2 = document.createElement('small'); b2.textContent = small
  meta.append(b1, b2)
  b.append(img, meta)
  b.onclick = () => select(entry)
  return b
}

function markActive() {
  for (const el of listEl.querySelectorAll('.lv-char')) {
    const on = current && el.dataset.kind === current.kind && el.dataset.id === current.id
    el.classList.toggle('active', !!on)
    el.setAttribute('aria-selected', String(!!on))
  }
}

/* ---------- 打开角色 ---------- */
async function select(entry) {
  if (current && current.kind === entry.kind && current.id === entry.id && (player || !frameEl.hidden)) return
  current = entry
  markActive()
  if (entry.kind === 'local') return openLocal(entry)
  return openLivLiv(entry)
}

async function openLivLiv(entry) {
  hideFrame()
  canvas.style.display = ''
  tray.hidden = false
  creditEl.hidden = false
  stopDevices()
  nameEl.textContent = entry.name
  subEl.textContent = 'LivLiv 精选角色'
  poster.src = '../characters/cover/' + entry.id + '.webp'
  poster.classList.add('show')
  showStatus('正在载入 ' + entry.name + '…')
  if (!player) player = new Player(canvas, { followPointer: 'page', maxPixelRatio: Math.min(2, window.devicePixelRatio || 1) })
  try {
    const info = await player.load('../characters/' + entry.id + '.livliv', { poster: '../characters/cover/' + entry.id + '.webp' })
    hideStatus()
    poster.classList.remove('show')
    subEl.textContent = (info.meta?.license?.id || 'LivLiv') + ' · 格式 v' + info.version + (entry.credit ? ' · ' + entry.credit : '')
    buildExpressions(info.expressions || [])
    buildActions()
    player.play()
    // 桌宠层要能驱动它：把实例挂到 window，`livliv-bus.js` 读它。
    window.__livliv = { player, entry, info }
    // 诊断用：每载入一次播放页 +1，父页面读它就能判断 iframe 有没有被重建
    try {
      if (window.top && window.top !== window) {
        window.top.__petBoots = (window.top.__petBoots || 0) + 1
      }
    } catch (e) { /* 跨域就忽略：同源反代下不会走到这里 */ }
    window.dispatchEvent(new CustomEvent('livliv:ready', { detail: window.__livliv }))
  } catch (e) {
    poster.classList.remove('show')
    showStatus(e?.message || '角色载入失败', true)
  }
}

function openLocal(entry) {
  stopDevices()
  if (player) player.pause()
  canvas.style.display = 'none'
  hideStatus()
  poster.classList.remove('show')
  tray.hidden = true
  creditEl.hidden = true
  nameEl.textContent = entry.name
  subEl.textContent = 'RuiC-2D 本机工程'
  frameEl.hidden = false
  frameEl.src = '/player.html?project=' + encodeURIComponent(entry.id) + '&bg=' + encodeURIComponent(bg)
}

function reloadFrame() {
  if (!current || current.kind !== 'local') return
  frameEl.src = '/player.html?project=' + encodeURIComponent(current.id) + '&bg=' + encodeURIComponent(bg)
}

function hideFrame() {
  if (!frameEl.hidden) { frameEl.hidden = true; frameEl.removeAttribute('src') }
}

/* ---------- 表情与动作 ---------- */
function press(button, row) {
  for (const b of row.querySelectorAll('button')) b.setAttribute('aria-pressed', String(b === button))
}

function buildExpressions(list) {
  exprsEl.replaceChildren()
  const neutral = document.createElement('button')
  neutral.type = 'button'; neutral.textContent = '自然'
  neutral.setAttribute('aria-pressed', 'true')
  neutral.onclick = () => { player.setExpression(null); press(neutral, exprsEl) }
  exprsEl.append(neutral)
  for (const e of list) {
    const b = document.createElement('button')
    b.type = 'button'; b.textContent = e.label; b.title = e.id
    b.onclick = () => { if (player.setExpression(e.id)) press(b, exprsEl) }
    exprsEl.append(b)
  }
}

const ACTIONS = [['nod', '点头'], ['shake', '摇头'], ['tilt', '歪头'], ['hop', '跳一下'], ['shy', '害羞']]
function buildActions() {
  actsEl.replaceChildren()
  for (const [id, label] of ACTIONS) {
    const b = document.createElement('button')
    b.type = 'button'; b.textContent = label
    b.onclick = () => player.act(id)
    actsEl.append(b)
  }
}

/* ---------- 设备：麦克风口型 / 摄像头追踪 ---------- */
function stopDevices() {
  if (mic) { try { mic.stop() } catch {} ; mic = null; $('lv-mic').setAttribute('aria-pressed', 'false') }
  if (cam) { try { cam.stop() } catch {} ; cam = null; $('lv-cam').setAttribute('aria-pressed', 'false') }
}

$('lv-mic').onclick = async () => {
  const btn = $('lv-mic')
  if (!player || !current || current.kind !== 'livliv') return showStatus('请先选一个 LivLiv 角色', true)
  if (mic) { stopDevices(); return }
  try {
    showStatus('正在打开麦克风…')
    const { startLipSync } = await import('./vendor/livliv/voice.js')
    mic = await startLipSync(player)
    hideStatus(); btn.setAttribute('aria-pressed', 'true')
  } catch (e) { showStatus('麦克风没打开：' + (e?.message || e), true) }
}

$('lv-cam').onclick = async () => {
  const btn = $('lv-cam')
  if (cam) { stopDevices(); return }
  try {
    await startCam()
    btn.setAttribute('aria-pressed', 'true')
  } catch (e) { showStatus('摄像头没开起来：' + (e?.message || e), true) }
}

/**
 * 打开摄像头面部追踪。
 * 顶栏按钮和「桌宠层自动开启」（?cam=1）共用这一支，避免两处实现走偏。
 */
function mirrorWanted() {
  try {
    const v = new URLSearchParams(location.search).get('mirror')
    if (v === '0') return false
    if (v === '1') return true
  } catch (e) {}
  {
    const saved = localStorage.getItem('youxing.camMirror')
    if (saved === '0') return false
    if (saved === '1') return true
  }
  // 实测（2026-11-13，探针 _axis.html 把参数钉死逐张判读）：
  //   angleX > 0  = 头转向屏幕左
  //   eyeBallX > 0 = 眼珠看向屏幕右
  // 两个参数在屏幕上是反的，所以 vendor 让头和眼珠取相反符号是刻意的
  // （tracking.js：头用 this.mirror?-1:1，眼珠用 this.mirror?1:-1），
  // 上一版把眼珠「补成同向」才是错的那一步。
  // mirror=true 时头跟着你走、观感像照镜子，这也是 vendor 自己的默认值。
  // 逃生口：?mirror=0 / ?mirror=1，或 localStorage.youxing.camMirror 写 '0' / '1'
  // （个别虚拟摄像头本身就把画面镜像过一次，那种机器上要反过来）。
  return true
}

async function startCam() {
  if (!player || !current || current.kind !== 'livliv') throw new Error('请先选一个 LivLiv 角色')
  if (cam) return cam
  showStatus('正在准备摄像头追踪（首次要加载约 3.6 MB 面部模型）…')
  await pinCamera()
  const { startFaceTracking } = await import('./vendor/livliv/tracking.js')
  try {
    cam = await startFaceTracking(player, {
      // 两条都必须是「相对播放页」的路径：页面在 /api/deskpet/pet/livliv.html 下，
      // 写成默认的 /mediapipe/wasm 会指到站点根，经后端反代必然 404（追踪静默失效）。
      modelUrl: 'mediapipe/face_landmarker.task',
      wasmUrl: 'mediapipe',
      // 镜像：照镜子的感觉——你往左偏，她也往左看，而不是相反。
      // vendor 里默认就是 true；这里用 URL 上的 ?mirror=0 / ?mirror=1 覆盖，
      // 方便对照实验（模型自带的 blendshape 左右语义在各家摄像头上并不统一）。
      mirror: mirrorWanted(),
      onProgress: (s) => {
        if (s.step === 'download') showStatus('正在加载追踪模型 ' + Math.round((s.progress || 0) * 100) + '%…')
        else if (s.step === 'prepare') showStatus('正在初始化追踪…')
        else if (s.step === 'camera') showStatus('正在打开摄像头…')
      },
    })
  } catch (e) {
    // 记住的设备可能被拔了/被占用：清掉，下次重新挑
    localStorage.removeItem(CAM_KEY)
    if (/Timeout starting video source|NotReadableError|AbortError/i.test(String(e?.name) + ' ' + String(e?.message))) {
      throw new Error('摄像头打不开（可能被别的程序占用，或设备已断开），关掉占用的程序再试一次')
    }
    throw e
  }
  hideStatus()
  return cam
}
window.__startLiveCamera = startCam

/* ---------- 摄像头设备选择 ----------
  这台机器的「默认」视频设备是 NVIDIA Broadcast 这类虚拟摄像头，getUserMedia
  会等 10 秒后抛 AbortError: Timeout starting video source；必须挑一个真能出流的
  物理摄像头，并把选中的 deviceId 记在本地，下次直接复用。
  做法是给只带 facingMode 的请求补上 deviceId —— 播放器自带的 tracking.js
  内部也是走 navigator.mediaDevices.getUserMedia，这里pin 一下即可，不改 vendor。 */
const CAM_KEY = 'youxing.camDeviceId'

function openStream(deviceId) {
  const video = deviceId
    ? { deviceId: { exact: deviceId }, width: 640, height: 480 }
    : { width: 640, height: 480, facingMode: 'user' }
  return navigator.mediaDevices.getUserMedia({ video })
}

/* 虚拟摄像头 / 手机投屏设备黑名单：这些设备调 getUserMedia 会弹
   「在移动设备上打开"连接至 Windows"」之类的配对窗（Phone Link / 一加互联），
   看起来"能打开"实则永远不出本地画面，必须排除，只用电脑自带的物理摄像头。 */
const CAM_BAD = /virtual|phone|link|连接|投屏|oneplus|android|ace\b|remote|obs|broadcast|虚拟|手机/i
/* 物理摄像头白名单关键词：命中就排最前（Integrated Camera / USB Camera 等）。 */
const CAM_GOOD = /integrated|usb|webcam|facetime|built-?in|集成|摄像头|高清/i

function camLabel(d) {
  return String(d?.label || '')
}

async function pickCamera() {
  const list = await navigator.mediaDevices.enumerateDevices()
  let cams = list.filter((d) => d.kind === 'videoinput' && d.deviceId)

  // 有 label 时（已授权）先剔除虚拟设备；label 为空（未授权）时保留全部，
  // 靠 openStream 实测 + 超时兜底，不误杀物理设备。
  const labeled = cams.filter((d) => camLabel(d))
  if (labeled.length) {
    const good = labeled.filter((d) => CAM_GOOD.test(camLabel(d)) && !CAM_BAD.test(camLabel(d)))
    const bad = labeled.filter((d) => CAM_BAD.test(camLabel(d)))
    cams = [...good, ...labeled.filter((d) => !good.includes(d) && !bad.includes(d)), ...bad]
  }

  // 记住的设备：必须是当前枚举列表里的、且不在黑名单里，才复用。
  const saved = localStorage.getItem(CAM_KEY)
  if (saved) {
    const hit = cams.find((d) => d.deviceId === saved)
    if (hit && !CAM_BAD.test(camLabel(hit))) {
      try {
        const s = await openStream(saved)
        s.getTracks().forEach((t) => t.stop())
        return saved
      } catch {
        localStorage.removeItem(CAM_KEY)
      }
    } else {
      localStorage.removeItem(CAM_KEY)  // 之前记的是虚拟设备，丢弃
    }
  }

  const tried = []
  for (const d of cams) {
    const label = camLabel(d)
    // label 可见时黑名单直接跳过：Phone Link 那个会弹「连接至 Windows」配对窗，
    // getUserMedia 挂起不返回，既拖死流程又拿不到本地画面。
    if (label && CAM_BAD.test(label)) {
      tried.push(label + '(虚拟/手机,跳过)')
      continue
    }
    let timer = 0
    try {
      // 每个设备都设 6 秒超时：label 为空时无法判断是不是虚拟设备，
      // 若它弹配对窗挂起，超时后继续试下一个物理摄像头，不拖死整个流程。
      const s = await Promise.race([
        openStream(d.deviceId),
        new Promise((_, rej) => { timer = setTimeout(() => rej(new Error('设备无响应')), 6000) }),
      ])
      clearTimeout(timer)
      s.getTracks().forEach((t) => t.stop())
      localStorage.setItem(CAM_KEY, d.deviceId)
      return d.deviceId
    } catch {
      clearTimeout(timer)
      tried.push(label || d.deviceId.slice(0, 6))
    }
  }
  throw new Error('没有可用的摄像头' + (tried.length ? '（试过：' + tried.join('、') + '）' : '（系统没枚举到设备）'))
}

async function pinCamera() {
  if (window.__youxingCamPinned) return window.__youxingCamPinned
  const dev = await pickCamera()
  const md = navigator.mediaDevices
  const orig = md.getUserMedia.bind(md)
  md.getUserMedia = (c) => {
    if (c && c.video) {
      const v = typeof c.video === 'object' ? c.video : {}
      if (!v.deviceId) c = { ...c, video: { ...v, deviceId: { exact: dev } } }
    }
    return orig(c)
  }
  window.__youxingCamPinned = dev
  return dev
}

/* ---------- 顶栏动作 ---------- */
$('lv-bg').onclick = () => {
  const i = BG_ORDER.indexOf(bg)
  setBackground(BG_ORDER[(i + 1) % BG_ORDER.length])
}

$('lv-reset').onclick = () => {
  if (!player) return
  player.view = { x: 0, y: 0, zoom: 1, head: false }
  player.resize()
}

$('lv-shot').onclick = () => {
  if (!player || !current || current.kind !== 'livliv') return showStatus('截图只对 LivLiv 角色有效', true)
  try {
    const url = player.snapshot()
    const a = document.createElement('a')
    a.href = url
    a.download = 'ruic2d-' + current.id + '-' + Date.now() + '.png'
    a.click()
  } catch (e) { showStatus('截图失败：' + (e?.message || e), true) }
}

const obsDialog = $('lv-obs-dialog')
$('lv-obs').onclick = () => {
  if (!current) return
  const sel = current.kind === 'local' ? 'local=' + encodeURIComponent(current.id) : 'id=' + encodeURIComponent(current.id)
  $('lv-obs-url').value = location.origin + '/livliv.html?' + sel + '&bg=' + (bg === 'transparent' ? 'transparent' : bg) + '&chrome=0'
  obsDialog.showModal()
}
$('lv-obs-close').onclick = () => obsDialog.close()
$('lv-obs-copy').onclick = async () => {
  const btn = $('lv-obs-copy')
  try { await navigator.clipboard.writeText($('lv-obs-url').value); btn.textContent = '已复制' }
  catch { $('lv-obs-url').select(); document.execCommand('copy'); btn.textContent = '已复制' }
  setTimeout(() => { btn.textContent = '复制' }, 1600)
}

/* ---------- 启动 ---------- */
async function boot() {
  setBackground(bg)
  if (q.get('chrome') === '0') {
    // html 也挂一份：livliv.css 里 `html,body{background:#181b23}` 给 html 也上了底色，
    // 只清 body 的话嵌进宿主页仍是一整块深蓝
    document.body.classList.add('chrome-off')
    document.documentElement.classList.add('chrome-off')
  }
  if (!Player.isSupported()) {
    showStatus('这个浏览器没有可用的 WebGL2，角色无法绘制。请用最新版 Chrome / Edge 打开。', true)
    return
  }
  try {
    const [idx, proj] = await Promise.all([
      fetch('../characters/index.json').then((r) => { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json() }),
      fetch('/api/projects').then((r) => (r.ok ? r.json() : [])).catch(() => []),
    ])
    characters = (Array.isArray(idx) ? idx : []).map((c) => ({ ...c, kind: 'livliv' }))
    locals = (Array.isArray(proj) ? proj : []).map((p) => ({ id: p.id, name: p.name, kind: 'local' }))
  } catch (e) {
    showStatus('角色索引载入失败：' + (e?.message || e), true)
    return
  }
  renderList()
  const wantId = q.get('id'), wantLocal = q.get('local')
  const first = (wantId && characters.find((c) => c.id === wantId))
    || (wantLocal && locals.find((l) => l.id === wantLocal))
    || characters[0]
    || locals[0]
  if (first) select(first)
  else showStatus('还没有可选角色', true)

  // 桌宠层用 ?cam=1 自动开追踪：chrome=0 下顶栏按钮是隐藏的，只能这样进
  if (q.get('cam') === '1' && first && first.kind === 'livliv') {
    setTimeout(() => {
      startCam().catch((e) => showStatus('摄像头没开起来：' + (e?.message || e), true))
    }, 400)
  }

  filterEl.oninput = () => renderList(filterEl.value)
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return
    if (e.target instanceof HTMLInputElement) return
    const all = [...characters, ...locals]
    const i = all.findIndex((c) => current && c.kind === current.kind && c.id === current.id)
    if (i < 0) return
    const next = all[(i + (e.key === 'ArrowRight' ? 1 : all.length - 1)) % all.length]
    select(next)
    e.preventDefault()
  })
}

boot()
