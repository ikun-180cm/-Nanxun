/**
 * 桌宠「驱动总线」。
 *
 * RuiC-2D 的播放器（pet/RuiC-2D/public/player.js）留了一个 BroadcastChannel 入口：
 * 同源页面往 `youxing-live` 通道里发 `{type:'frame', id, params, ...}`，
 * 播放器就按这些参数画一帧（`params` 的键就是 rig 的参数名：
 * angleX/angleY/angleZ/bodyAngleZ/breath/eyeLOpen/eyeROpen/mouthOpen/mouthForm/gazeX/gazeY）。
 * 超过 700ms 没收到帧，播放器自动回落到自己的待机动作——所以这里要持续发。
 *
 * 我们分两件事：
 *   speak(seconds) —— 让嘴跟着说话动，眼睛偶尔眨，头轻轻晃；
 *   emote(name)    —— 换神态（开心/难过/生气/惊讶/害怕/嫌弃/中性），说话时也保留。
 *
 * 为什么要从系统这一侧驱动，而不是让播放器自己动：
 * 播放器不知道「她现在在说什么、什么心情」，只有后端知道。这样通话口型、聊天情绪
 * 才能跟真实回复对上，而不是随机扭。
 */

const CHANNEL = 'youxing-live'

// 神态 → rig 参数。数值都在 rig 的取值范围内（mouthForm 负数是撇嘴，正数是笑）。
const MOODS = {
  neutral: {},
  happy: { mouthForm: 0.55, angleZ: 3.4, bodyAngleZ: 1.2, breath: 0.55 },
  sad: { mouthForm: -0.34, angleX: -4.2, gazeY: 0.22, breath: 0.22 },
  angry: { mouthForm: -0.2, angleZ: -3.2, bodyAngleZ: -1.4, gazeY: -0.1 },
  fear: { mouthForm: -0.12, eyeLOpen: 1.18, eyeROpen: 1.18, angleX: 2.6 },
  surprised: { mouthOpen: 0.42, eyeLOpen: 1.24, eyeROpen: 1.24, angleX: 2.2 },
  disgust: { mouthForm: -0.46, angleZ: -2.2, gazeY: -0.18 },
  love: { mouthForm: 0.62, angleZ: 4.2, bodyAngleZ: 1.6, breath: 0.6 },
  sleepy: { eyeLOpen: 0.55, eyeROpen: 0.55, angleX: -5.0, breath: 0.18 }
}

const DEFAULTS = {
  angleX: 0, angleY: 0, angleZ: 0, bodyAngleZ: 0,
  breath: 0.3, eyeLOpen: 1, eyeROpen: 1,
  mouthOpen: 0, mouthForm: 0, gazeX: 0, gazeY: 0,
  // 眉毛：livliv 的「面部形态变化」靠它，向上看抬眉、向下看压眉
  browL: 0, browR: 0
}

const state = {
  chan: null,
  timer: null,
  project: '',
  mood: 'neutral',
  speakingUntil: 0,
  speakStart: 0,
  speakLen: 0,
  blinkAt: 0,
  t0: 0,
  // 指针位置（归一化 -1..1）：父页 mousemove 写进来，tick 里叠加到转头和眼珠
  pointer: null
}

function now() {
  return typeof performance !== 'undefined' ? performance.now() : Date.now()
}

/** 说话时的口型包络：3.2Hz 的开合，幅度带一点随机，才不像机器人打点。 */
function mouthAt(t) {
  const rate = 3.2
  const phase = (t / 1000) * rate * Math.PI * 2
  const raw = (Math.sin(phase) + 1) / 2
  const wobble = 0.65 + 0.35 * Math.sin(phase * 2.7 + 1.1)
  return Math.max(0, Math.min(1, raw * wobble * 0.85))
}

/**
 * 记录指针位置（归一化到 -1..1），桌宠会「看」过去：转头 + 眼珠偏移。
 *
 * 为什么不靠 livliv 自己的 followPointer：它在 iframe 里跑，只认自己窗口里的
 * 鼠标，父页的光标它收不到，所以部署进系统后就不跟了。改成父页监听、经总线送过来。
 */
/**
 * 摄像头追踪的开关状态。开着的时候，头/眼/眉全部交给 tracking，
 * 指针只保留「身体/呼吸/嘴型」这些不抢方向的部分（第 6 条）。
 */
export function setTracking(on) {
  state.tracking = !!on
}

export function pointer(nx, ny) {
  const x = Math.max(-1, Math.min(1, Number(nx) || 0))
  const y = Math.max(-1, Math.min(1, Number(ny) || 0))
  state.pointer = { x, y, at: now() }
}

function tick() {
  if (!state.chan) return
  const t = now()
  const mood = MOODS[state.mood] || {}
  const params = { ...DEFAULTS }

  // 待机也要有呼吸和轻微晃动，否则停在那里像张图
  const s = (t - state.t0) / 1000
  params.angleX += Math.sin(s * 0.65) * 4
  params.angleZ += Math.sin(s * 0.9) * 2.5
  params.bodyAngleZ += Math.sin(s * 0.7) * 1.5
  params.breath = (Math.sin(s * 1.5) + 1) * 0.42

  // 眨眼：每 3.2~5.2 秒一次，闭合 0.16 秒
  if (t > state.blinkAt) {
    state.blinkAt = t + 1600 + Math.random() * 2000
    state.blink = t + 160
  }
  if (state.blink && t < state.blink) {
    const k = 1 - Math.abs((t - (state.blink - 80)) / 80)
    params.eyeLOpen = Math.max(0, Math.min(1, k))
    params.eyeROpen = params.eyeLOpen
  }

  // 说话中：嘴动 + 头部小幅前倾，眼睛稍微睁大一点
  const speaking = t < state.speakingUntil
  if (speaking) {
    const local = t - state.speakStart
    params.mouthOpen = 0.15 + mouthAt(local) * 0.8
    params.angleX += Math.sin(local / 320) * 1.6
    params.eyeLOpen = Math.min(1.15, (params.eyeLOpen || 1) + 0.06)
    params.eyeROpen = params.eyeLOpen
  }

  // 神态叠在最上面（说话时也保留表情，不然讲到一半脸是木的）
  Object.keys(mood).forEach((k) => {
    const v = mood[k]
    params[k] = k === 'mouthOpen' ? Math.max(params.mouthOpen, v) : v
  })

  // 目光跟鼠标。
  // 轴线说明（2026-11-13 用探针钉死参数逐张判读，别再照抄 vendor 注释）：
  // angleX 正数 = 头转向**屏幕左**；eyeBallX 正数 = 眼珠看向**屏幕右**——两者屏幕方向相反。
  // 所以鼠标在右下角要「头往右转」时 angleX 得取负，珠子才是正号。
  // 手停下时不要立刻回正：保持 8 秒，再用 2 秒缓慢回到正中，否则一停就像「定住了」。
  //
  // 垂直方向必须比水平更用力才看得出来：rig 的 pitch 只有 0.24，
  // 光靠 angleY 几乎不动脸，所以「往上/往下看」主要靠珠子 + 眉毛 + 眼皮。
  // 摄像头接手时，指针一律不碰方向：否则 tracking 每帧算出来的角度会被我们盖掉，
  // 表现成「开了追踪她也只看鼠标」。
  const pin = state.tracking ? null : state.pointer
  // 指针这一路有没有在驱动？要原样告诉桌宠层：没驱动时它必须**别写**视线那几个参数，
  // 否则摄像头追踪算出来的 eyeBall/angle 每帧都会被我们写的 0 盖掉（表现为「开了摄像头她也不看我」）。
  let ptrActive = false
  if (pin) {
    const age = t - pin.at
    const HOLD_MS = 8000
    const FADE_MS = 2000
    let k = 0
    if (age <= HOLD_MS) k = 1
    else if (age <= HOLD_MS + FADE_MS) k = 1 - (age - HOLD_MS) / FADE_MS
    if (k > 0) {
      ptrActive = true
      const px = Math.max(-1, Math.min(1, pin.x || 0))
      const py = Math.max(-1, Math.min(1, pin.y || 0))
      // 符号按「在用角色包」的朝向约定来，不能靠推理：
      // 实测 v06 里 angleX 为正 = 头转向屏幕右；1112-398631 的包正好相反。
      // 换了角色包如果方向又反，改的只有这一行。
      params.angleX += px * 14 * k
      // 纵向靠「点头」，但只能给一点点：pitch 调大以后头发会先糊到脸上，
      // 所以头动的幅度压在 6° 以内，「看得出在往哪看」主要由眉毛 + 眼皮 + 珠子完成。
      params.angleY += -py * 6 * k
      params.gazeX += px * 0.9 * k
      // 这一版渲染器里虹膜纵向位移会被眼眶钳住，纵向观感主要靠角度 + 眉毛 + 眼皮，
      // 珠子做辅助。注意符号：eyeBallY 正数 = 珠子往上，而 py 正数 = 鼠标在下方，
      // 所以这里要和 angleY 一样取负，否则「鼠标在上面、珠子却往下看」。
      params.gazeY += -py * 0.7 * k
      // 抬眉 / 压眉：browLY 正数 = 抬眉。鼠标在上（py<0）要抬眉。
      params.browL += -py * 1.0 * k
      params.browR += -py * 1.0 * k
      // 往上看睁大、往下看压眼皮
      params.eyeLOpen += -py * 0.32 * k
      params.eyeROpen += -py * 0.32 * k
    }
  }

  state.last = params
  state.lastPtr = ptrActive
  try {
    state.chan.postMessage({ type: 'frame', id: state.project, params, ptr: ptrActive })
  } catch (e) {
    // 通道被关掉就算了，别让桌宠把页面拖崩
  }
}

/** 调试用：最近一帧真正发出去的参数（`?petdbg=1` 时桌宠角标会读它）。 */
export function lastParams() {
  return state.last || null
}

/** 挂到当前形象包上（聊天页/通话页 mounted 时调一次）。 */
export function attach(project) {
  if (!project) return
  if (state.chan && state.project === project && state.timer) return
  detach()
  state.project = project
  state.t0 = now()
  state.blinkAt = now() + 2200
  state.blink = 0
  try {
    state.chan = typeof BroadcastChannel !== 'undefined' ? new BroadcastChannel(CHANNEL) : null
  } catch (e) {
    state.chan = null
  }
  if (!state.chan) return
  state.timer = setInterval(tick, 50)
}

export function detach() {  if (state.timer) {
    clearInterval(state.timer)
    state.timer = null
  }
  if (state.chan) {
    try { state.chan.close() } catch (e) {}
    state.chan = null
  }
  state.project = ''
  state.mood = 'neutral'
  state.speakingUntil = 0
}

/** 说一句话，嘴跟着动 seconds 秒（TTS 播放时长）。 */
export function speak(seconds, text) {
  // 时长拿不到（流式音频常见 duration=0/NaN）时按字数估：中文约 0.14 秒一个字。
  // 不估的话调用方一个 `if (d > 0.3)` 就把嘴整个跳过，通话时看着像没说话。
  let dur = Number(seconds) || 0
  if (!(dur > 0.3)) {
    const n = String(text || '').length
    dur = Math.max(0.9, Math.min(9, n * 0.14))
  }
  const ms = dur * 1000
  const t = now()
  state.speakStart = t
  state.speakLen = ms
  state.speakingUntil = t + ms
}

/**
 * 停嘴（用户打断 / 挂断 / 一段播完）。
 * force=false 时，刚开嘴 250ms 内的 hush 会被忽略：音频播不出来（onError 立刻回调）
 * 不该把嘴一起关上，否则「说话没动嘴」的观感就是这么来的。真正挂断请传 true。
 */
export function hush(force) {
  if (!force && state.speakingUntil && now() - state.speakStart < 250) return
  state.speakingUntil = 0
}

/** 换神态；不传就回中性。 */
export function emote(name) {
  state.mood = MOODS[name] ? name : 'neutral'
}

/** 后端给的情绪标签（中文/英文都容错）→ 神态。 */
export function moodFromLabel(label) {
  const s = String(label || '').toLowerCase()
  if (!s) return 'neutral'
  if (/happy|开心|高兴|笑|喜悦|愉快|兴奋/.test(s)) return 'happy'
  if (/sad|难过|悲伤|低落|失落|委屈|沮丧/.test(s)) return 'sad'
  if (/angry|生气|愤怒|烦|气/.test(s)) return 'angry'
  if (/fear|害怕|恐惧|焦虑|紧张/.test(s)) return 'fear'
  if (/surprise|惊讶|吃惊|震惊/.test(s)) return 'surprised'
  if (/disgust|嫌弃|厌恶|无语/.test(s)) return 'disgust'
  if (/love|喜欢|爱|亲|撒娇/.test(s)) return 'love'
  if (/sleep|困|睡|累|疲/.test(s)) return 'sleepy'
  return 'neutral'
}

/**
 * 表情（LivLiv 的「笑 / 说话 / 生气」这类整体表情层）。
 * kind 用语义名，具体 id 由 `livliv-bus.js` 按角色包的 label 反查——
 * 表情 id 是随角色走的（这份小鱼是 smile/x_7a25e2/angry），写死就会换个包就失灵。
 * 传 null / 空 表示「自然」。
 */
export function expression(kind) {
  if (!state.chan) return
  try {
    state.chan.postMessage({ type: 'expr', id: state.project, kind: kind || null })
  } catch (e) {}
}

/**
 * 一次性动作：点头 / 摇头 / 歪头 / 跳一下 / 害羞。
 * 和表情不同，动作是「播一下」，不需要也不会自动复位。
 */
export function act(id) {
  if (!state.chan || !id) return
  try {
    state.chan.postMessage({ type: 'act', id, project: state.project })
  } catch (e) {}
}

export default {
  attach, detach, speak, hush, emote, moodFromLabel, pointer, expression, act, setTracking
}
