/**
 * LivLiv 桌宠的驱动桥。
 *
 * 前端的 `frontend/src/utils/petBus.js` 每 50ms 往 BroadcastChannel('youxing-live')
 * 发一帧 `{type:'frame', id, params}`；RuiC-2D 的 `player.js` 里有对应的监听器，
 * LivLiv 的官方 `Player`（vendor/livliv）没有——所以这个文件就是它的监听器。
 *
 * 为什么走这条路而不是让 livliv.js 自己动：
 *   只有后端知道「她此刻在说什么、什么情绪」，口型要跟真实回复对上，
 *   不能靠播放器自己随机扭。桌宠层也不该反过来去问页面状态。
 *
 * 参数映射（两套 rig 名字不一样，这里做一次翻译）：
 *   angleX/Y/Z   → 同名（角度，±30）
 *   bodyAngleZ   → bodyZ（±10）
 *   eyeLOpen/eyeROpen → 同名（0..1）
 *   mouthOpen    → 同名（0..1）
 *   mouthForm    → smile（前端正数是笑、负数是撇嘴；LivLiv 只有 0..1，撇嘴就取 0）
 *   gazeX/gazeY  → eyeBallX/eyeBallY（±1）
 *   browL/browR  → browLY/browRY（±1；抬眉/压眉，看上看下时脸上真正能看出来的变化）
 *   breath       → 同名（0..1）
 *
 * 700ms 没收到新帧就交还给 Player 自己的待机动作——别让桌宠卡在最后一帧上。
 */

const CHANNEL = 'youxing-live'
const STALE_MS = 700

const last = { at: 0, params: null }

function clamp(v, lo, hi) {
  const n = Number(v)
  if (!Number.isFinite(n)) return 0
  return n < lo ? lo : n > hi ? hi : n
}

/** 前端那一套参数 → LivLiv 的 rig 参数。
 *
 *  withPointer=false 时**不写**视线相关的键（角度、眼珠、眉毛、眼皮）：
 *  这几项一旦写死，播放器自己的摄像头追踪（每帧算 eyeBallX/eyeBallY）和眨眼
 *  都会被我们盖掉，表现就是「开了摄像头她也不看我」。嘴型/笑意/呼吸照常写。
 */
function translate(p, withPointer) {
  const out = {
    bodyZ: clamp((p.bodyAngleZ || 0) * 2, -10, 10),
    mouthOpen: clamp(p.mouthOpen, 0, 1),
    smile: clamp(p.mouthForm, 0, 1),
    breath: clamp(p.breath == null ? 0.3 : p.breath, 0, 1)
  }
  if (!withPointer) return out
  out.angleX = clamp(p.angleX, -30, 30)
  out.angleY = clamp(p.angleY, -30, 30)
  out.angleZ = clamp(p.angleZ, -30, 30)
  // 名字照 vendor/livliv/chunks/params-*.js 的 rig 参数：是 eyeLOpen/eyeROpen，
  // 不是 eyeL/eyeR（写错名字 e.params 里查不到，眨眼那条就一直是播放器自己在管）
  out.eyeLOpen = clamp(p.eyeLOpen == null ? 1 : p.eyeLOpen, 0, 1)
  out.eyeROpen = clamp(p.eyeROpen == null ? 1 : p.eyeROpen, 0, 1)
  out.eyeBallX = clamp(p.gazeX, -1, 1)
  out.eyeBallY = clamp(p.gazeY, -1, 1)
  // 眉毛同理：rig 里叫 browLY/browRY，`deform()` 用它做面部形变
  out.browLY = clamp(p.browL, -1, 1)
  out.browRY = clamp(p.browR, -1, 1)
  return out
}

/**
 * 表情/动作的语义名 → 这份模型包里的实际 id。
 *
 * 表情 id 是随角色走的（这份小鱼是 `smile` / `x_7a25e2` / `angry`，别的包可能不一样），
 * 所以不写死 id，而是按 label 里的中文找：找到哪个用哪个，找不到就不动。
 * 动作 id 是播放器内置的固定集合（nod/shake/tilt/hop/shy），可以直接用。
 */
const EXPR_LABEL = { talk: '说话', smile: '笑', angry: '生气' }

function findExpression(player, kind) {
  const want = EXPR_LABEL[kind]
  if (!want) return null
  const info = (window.__livliv && window.__livliv.info) || {}
  const list = (info.expressions || []).filter(Boolean)
  const hit = list.find((e) => {
    const lb = e && e.label
    if (!lb) return false
    if (typeof lb === 'string') return lb === want
    return lb.zh === want || lb.en === want || Object.values(lb).includes(want)
  })
  return hit ? hit.id : null
}

/** 前端语义 → 播放器调用。找不到对应表情就退回「自然」。 */
function applyExpression(player, kind) {
  try {
    if (!kind) { player.setExpression(null); return }
    const id = findExpression(player, kind)
    player.setExpression(id || null)
  } catch (e) {}
}

function applyAction(player, id) {
  if (!id) return
  try { player.act(id) } catch (e) {}
}

function install(player) {
  if (!player || player.__youxingAttached) return
  player.__youxingAttached = true
  player.use({
    // 必须排在播放器自己的 update 之后：它的 tracking 分支每帧都会写
    // target.eyeBallX/eyeBallY（没开摄像头时写 0），order 太小就会被它覆盖，
    // 表现就是「头会动、眉毛眼皮会动，只有眼珠死在中线」。
    order: 999,
    update(e) {
      // 超过 700ms 没帧：什么都不写，让播放器的待机动画接管
      if (!last.params || performance.now() - last.at > STALE_MS) return
      const p = last.params
      Object.keys(p).forEach((k) => {
        if (k in e.params) e.params[k] = p[k]
      })
    }
  })
}

function hookPlayer() {
  const box = window.__livliv
  if (box && box.player) install(box.player)
}

if (window.__livliv && window.__livliv.player) {
  hookPlayer()
} else {
  window.addEventListener('livliv:ready', hookPlayer)
}

try {
  const chan = new BroadcastChannel(CHANNEL)
  chan.onmessage = (ev) => {
    const msg = ev.data
    if (!msg) return
    const player = (window.__livliv && window.__livliv.player) || null
    // 表情：'talk' / 'smile' / 'angry' / null（自然）
    if (msg.type === 'expr') {
      if (player) applyExpression(player, msg.kind || null)
      return
    }
    // 动作：nod / shake / tilt / hop / shy
    if (msg.type === 'act') {
      if (player) applyAction(player, msg.id)
      return
    }
    if (msg.type !== 'frame' || !msg.params) return
    // ptr=true 才写视线那几个参数；false 时留空，让播放器自己的摄像头追踪/眨眼接着说
    last.params = translate(msg.params, !!msg.ptr)
    last.at = performance.now()
  }
} catch (e) {
  // 没有 BroadcastChannel（老浏览器 / 隐私模式）：桌宠就退回自己的待机动画，不报错
}
