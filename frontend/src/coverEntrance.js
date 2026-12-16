// 封面入场【硬壳开书版】：合上的硬壳书平移到主视觉中心 → 双手缓缓掀开硬壳 →
// 硬壳刚体翻到左侧（背面＝第一章简介），底下登录页随进度从左向右显现。
// 与上一版「软纸连续翻页」彻底不同：这一版只翻一次硬壳，且封面是刚体（rotateY，不卷曲）。
import { printPage } from './paperTurn'

const DEV = import.meta.env.DEV
const SLOW = DEV ? (Number(new URLSearchParams(location.search).get('slow')) || 1) : 1

const FLY = 620 * SLOW                       // 合上的书平移到中缝右侧
const HANDS = 420 * SLOW                     // 双手就位（扶书 / 捏右上）
// 「翻页速度为普通书页翻开速度的 0.6 倍」→ 时长 = 普通 / 0.6。
const BASE_TURN = 1060                       // paperTurn 带手单次翻页基准时长
const TURN = Math.round(BASE_TURN / 0.6) * SLOW
const SETTLE = 380 * SLOW                    // 入场手归位到静置位的时长

const wait = ms => new Promise(r => setTimeout(r, ms))

// 手与硬壳必须共用同一条角度曲线才能始终咬合：把缓动烘焙进关键帧，
// 动画本身用 linear 时间轴。否则「硬壳两帧走缓动、手按线性角度取值」会在中段脱节。
// 与 paperTurn 的 cubic-bezier(.5,.02,.3,1) 观感一致的 ease-in-out 采样。
const ease = t => t < .5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2
// 生成 N+1 个 {p:eased} 关键点（p 为硬壳/手共用的真实角度进度 0→1）
const easedSteps = N => Array.from({ length: N + 1 }, (_, i) => ({ off: i / N, p: ease(i / N) }))

/**
 * @param veil       入场覆盖层（main 的 padding box）
 * @param coverCopy  printPage 得到的封面硬壳副本（含 canvas）
 * @param fromRect   封面书在屏幕上的原始矩形
 * @param introCopy  第一章简介（登录页左页 .leaf.intro 的克隆），放在硬壳背面
 * @param targetRect 真实登录页 .spread 的矩形（页面已在幕后就位）
 * @param dom        { bg,bookHost,coverSlot,backSlot,under,flipHand,holdHand }
 *                   backSlot=硬壳背面容器（放第一章简介）；under=登录页克隆揭示层；
 *                   flipHand=左手(翻)，holdHand=右手(扶)
 * @param onFinish   收尾
 * @returns cancel()
 */
export function playCoverEntrance({ veil, coverCopy, fromRect, introCopy, targetRect, dom, onFinish }) {
  const { bg, bookHost, coverSlot, backSlot, under, spreadCopy, flipHand, holdHand, restLeft, restRight } = dom
  const reduce = matchMedia('(prefers-reduced-motion: reduce)').matches
  if (reduce || !coverCopy || !veil || !targetRect || !under || !spreadCopy || !flipHand || !holdHand) {
    onFinish?.()
    return () => {}
  }

  let cancelled = false
  const cleanups = []
  const cancel = () => {
    cancelled = true
    cleanups.splice(0).forEach(fn => { try { fn() } catch {} })
  }

  const vr = veil.getBoundingClientRect()
  const local = r => ({ left: r.left - vr.left, top: r.top - vr.top, width: r.width, height: r.height })
  const start = local(fromRect)
  const full = local(targetRect)
  // 合上的书＝对开的右半页：宽＝单页宽，高＝展开页高；书脊落在对开中缝。
  const halfW = full.width / 2
  const closed = { left: full.left + halfW, top: full.top, width: halfW, height: full.height }
  const spine = full.left + halfW

  // 封面副本铺满 flight 壳；封面本身带 hover 变换，入场里一律清掉。
  Object.assign(coverCopy.style, {
    position: 'absolute', inset: '0', width: '100%', height: '100%', margin: '0',
  })
  coverSlot.replaceChildren(coverCopy)
  // 硬壳背面＝第一章简介，铺满背面；先隐藏，翻过中线后才显示。
  if (introCopy) {
    Object.assign(introCopy.style, {
      position: 'absolute', inset: '0', width: '100%', height: '100%', margin: '0',
    })
    backSlot.replaceChildren(introCopy)
  }
  backSlot.style.opacity = '0'
  // 登录页揭示层铺满整个对开。关键：初始必须完全隐藏——书还在飞行途中时若露出右半页
  // （读者书签表单），就会出现「点击后书移到目标位瞬间直接闪现登录页」的穿帮。
  Object.assign(spreadCopy.style, { position: 'absolute', inset: '0', width: '100%', height: '100%', margin: '0' })
  // 揭示层只要书页内容；克隆带来的静置双手/翻页按钮/书签会与入场的两只手重复，清掉。
  spreadCopy.querySelectorAll('.rest-hands,.edge,.ribbons').forEach(n => n.remove())
  under.replaceChildren(spreadCopy)
  Object.assign(under.style, {
    left: `${full.left}px`, top: `${full.top}px`, width: `${full.width}px`, height: `${full.height}px`,
    clipPath: `inset(0 0 0 ${halfW}px)`, opacity: '0',
  })
  flipHand.style.visibility = 'hidden'
  holdHand.style.visibility = 'hidden'

  const run = async () => {
    // 1) 合上的书：封面原位 → 中缝右侧，尺寸收成单页宽。
    Object.assign(bookHost.style, {
      left: `${start.left}px`, top: `${start.top}px`,
      width: `${start.width}px`, height: `${start.height}px`,
    })
    const fly = bookHost.animate([
      { left: `${start.left}px`, top: `${start.top}px`, width: `${start.width}px`, height: `${start.height}px` },
      { left: `${closed.left}px`, top: `${closed.top}px`, width: `${closed.width}px`, height: `${closed.height}px` },
    ], { duration: FLY, easing: 'cubic-bezier(.22,.8,.24,1)', fill: 'forwards' })
    cleanups.push(() => fly.cancel())
    // ?flyPause=0.5 定格飞行中段，检查书就位前是否误露登录页；正式链接不带。
    const flyPause = DEV ? Number(new URLSearchParams(location.search).get('flyPause')) : 0
    if (flyPause > 0 && flyPause < 1) setTimeout(() => {
      fly.pause(); fly.currentTime = FLY * flyPause
    }, 40)
    await fly.finished.catch(() => {})
    if (cancelled) return
    Object.assign(bookHost.style, {
      left: `${closed.left}px`, top: `${closed.top}px`,
      width: `${closed.width}px`, height: `${closed.height}px`,
    })
    fly.cancel()

    // 2) 双手就位：右手扶书的右下方，左手捏住书的右上角（自由缘）准备掀壳。
    //    Hands 的指尖在锚点，translate 给锚点屏幕坐标（相对 veil）。
    //    左手必须精确落在自由缘（右缘 100%），与下面 grip 起点 p=0 完全同点——
    //    早先用 .92 会把手放在书内约 70px，既浮在封面上、又和下一段弧线起点跳变。
    const holdX = closed.left + closed.width * .9
    const holdY = closed.top + closed.height * .82
    const flipX = closed.left + closed.width
    const flipY = closed.top + closed.height * .16
    holdHand.style.transform = `translate(${holdX}px,${holdY}px) rotate(0deg)`
    flipHand.style.transform = `translate(${flipX}px,${flipY}px) rotate(0deg)`
    flipHand.style.visibility = 'visible'
    holdHand.style.visibility = 'visible'
    const hi = holdHand.animate([{ opacity: 0 }, { opacity: 1 }], { duration: HANDS, fill: 'forwards' })
    const fi = flipHand.animate([{ opacity: 0 }, { opacity: 1 }], { duration: HANDS, fill: 'forwards' })
    cleanups.push(() => { hi.cancel(); fi.cancel() })
    await Promise.all([hi.finished, fi.finished]).catch(() => {})
    if (cancelled) return
    await wait(180 * SLOW)
    if (cancelled) return

    // 3) 双手掀开硬壳。刚体绕书脊（左边缘）rotateY 0 → -180°，不卷边、不形变。
    //    翻过中线后背面显示第一章简介；登录页按同一进度从左向右显现。
    //    左手指尖沿右上→左上弧线跟随页角，右手始终扶在右下。
    const hard = bookHost.querySelector('.hardcover-rigid')
    // 硬壳与手共用同一串 eased 角度：每帧 p 相同 → 手始终贴在硬壳自由缘上。
    const steps = easedSteps(48)
    const timing = { duration: TURN, easing: 'linear', fill: 'forwards' }
    const grip = steps.map(({ off, p }) => {
      const ang = Math.PI * p
      const gx = spine + halfW * Math.cos(ang)
      const gy = closed.top + closed.height * .16 - Math.sin(ang) * closed.height * .10
      return { transform: `translate(${gx}px,${gy}px) rotate(${-18 * p}deg)`, offset: off }
    })
    const hardFrames = steps.map(({ off, p }) => ({ transform: `rotateY(${-180 * p}deg)`, offset: off }))
    const hardTurn = hard.animate(hardFrames, timing)
    const handTurn = flipHand.animate(grip, timing)
    const backFade = backSlot.animate([
      { opacity: 0, offset: 0 }, { opacity: 0, offset: .5 }, { opacity: 1, offset: 1 },
    ], timing)
    // 右半页表单只在硬壳翻过中线（offset .5）后才淡入：封面没翻过时绝不露出登录页内容。
    // clip 恒为「只露右半」——左半页由硬壳背面的第一章简介承担，不靠揭示层，避免两处简介叠加。
    const underFade = under.animate([
      { opacity: 0, offset: 0 }, { opacity: 0, offset: .5 }, { opacity: 1, offset: 1 },
    ], timing)
    // 重量感：书翻到竖直（约 50%）时投影拉长加深，落定后收回——模拟硬壳抬起的受光变化。
    // 投影重量感：不用 filter:drop-shadow 逐帧动画（会让整本书每帧重新栅格化+高斯模糊，
    // 实测最长帧 125ms、明显卡顿）。改用一张独立的柔和阴影 div，只做 transform/opacity
    // 动画（GPU 合成、不重绘内容）。它挂在 bookHost 下、与 3D 旋转的 hardcover-rigid 平级，
    // 自身不参与 rotateY，因此投影能平滑拉长加深而不拖累翻壳帧率。
    const shadowEl = document.createElement('i')
    shadowEl.className = 'entrance-shadow'
    bookHost.insertBefore(shadowEl, hard)
    const shadow = shadowEl.animate([
      { transform: 'translate(0,0) scale(1)', opacity: '.55', offset: 0 },
      { transform: `translate(${-halfW * .16}px, ${closed.height * .05}px) scale(1.06)`, opacity: '.9', offset: .5 },
      { transform: 'translate(0,2px) scale(1)', opacity: '.6', offset: 1 },
    ], timing)
    const motions = [hardTurn, handTurn, backFade, underFade, shadow]
    cleanups.push(() => { motions.forEach(a => a.cancel()); shadowEl.remove() })
    for (const a of motions) a.startTime = document.timeline.currentTime

    const freeze = DEV ? Number(new URLSearchParams(location.search).get('pause')) : 0
    if (freeze > 0 && freeze < 1) setTimeout(() => {
      for (const a of motions) { a.pause(); a.currentTime = TURN * freeze }
    }, 40)

    await hardTurn.finished.catch(() => {})
    if (cancelled) return
    hard.style.transform = 'rotateY(-180deg)'
    backSlot.style.opacity = '1'
    // 固化动画终点再 cancel，避免回退：右半页表单显示、阴影回到落定值。
    under.style.opacity = '1'
    // 固化阴影 div 的终点（cancel 动画后靠 inline 维持），不再写 filter。
    shadowEl.style.cssText += ';transform:translate(0,2px) scale(1);opacity:.6'
    // 左半页交给硬壳背面简介，右半页是表单，拼成的画面与幕后的真实登录页一致；
    // under 的 clip 全程「只露右半」不变，避免左页简介从底下提前露出。

    // 4) 手腕交接（无缝，不回位、不闪烁）：
    //    先把左手翻页终点固化到 inline style —— handTurn 是 fill:forwards，直接 cancel()
    //    会让 transform 回退到翻页前写在 inline 的右上角初始锚点，这正是「左手先回初始位」的根因。
    //    固化后再 cancel，各元素都停在视觉终点，不会跳回。
    const endTransform = grip[grip.length - 1].transform
    flipHand.style.transform = endTransform
    motions.forEach(a => a.cancel())
    // 纸幕保持不透明，幕后的真实静置手始终被盖住，直到 veil 卸载的同一帧才接管。

    //    入场双手从翻页终点平滑归位到真实静置手的锚点，外观同时收敛到静置态
    //    （左手缩小到 .86、压暗到 .68；右手本就是 rest 手，只做位移）。
    //    到位后停在原地，onFinish 卸载 veil 时真实静置手在完全相同的坐标接管，
    //    于是看起来是「同一只手留在左下/右下」，既无回位也无闪烁。
    const anchor = el => {
      if (!el) return null
      const r = el.getBoundingClientRect()
      return { x: r.left - vr.left, y: r.top - vr.top }
    }
    const lp = anchor(restLeft), rp = anchor(restRight)
    const restTiming = { duration: SETTLE, easing: 'cubic-bezier(.4,0,.2,1)', fill: 'forwards' }
    const moves = []
    if (lp) moves.push(flipHand.animate([
      { transform: endTransform, opacity: '1' },
      { transform: `translate(${lp.x}px,${lp.y}px) rotate(0deg) scale(.86)`, opacity: '.68' },
    ], restTiming))
    if (rp) moves.push(holdHand.animate([
      { transform: holdHand.style.transform },
      { transform: `translate(${rp.x}px,${rp.y}px) rotate(0deg)` },
    ], restTiming))
    if (moves.length) cleanups.push(() => moves.forEach(a => a.cancel()))
    // ?settlePause=0.5 定格归位中段，专供逐帧检查手部交接；正式链接不带。
    const settlePause = DEV ? Number(new URLSearchParams(location.search).get('settlePause')) : 0
    if (settlePause > 0 && settlePause < 1) setTimeout(() => {
      for (const a of moves) { a.pause(); a.currentTime = SETTLE * settlePause }
    }, 40)
    await Promise.all(moves.map(a => a.finished)).catch(() => {})
    if (cancelled) return
    // 不 cancel moves：让 fill:forwards 维持终点姿态直到 veil 卸载，避免 inline 与动画优先级打架产生跳变。
    onFinish?.()
  }

  run().catch(err => {
    console.warn('封面入场中断', err)
    if (!cancelled) onFinish?.()
  })
  return cancel
}

/* ============================================================================
 * 封面退场【入场的倒放】：从第一章登录页合书返回封面。
 * 严格按入场的逆序播放：手归位到翻页位 → 硬壳合上 → 双手淡出 → 书飞回封面原位。
 * 复用同一套 veil / bookHost / backSlot / under / 两只手，几何与入场完全相同。
 * ========================================================================== */

/**
 * @param veil       入场覆盖层
 * @param coverCopy  封面硬壳副本（正面）
 * @param introCopy  第一章简介副本（硬壳背面）
 * @param spreadCopy 登录页克隆（揭示层）
 * @param fromRect   封面书原位矩形（书的飞行终点）
 * @param targetRect 登录页 .spread 矩形（书的飞行起点，此刻已在幕后就位封面页）
 * @param dom        { bg,bookHost,coverSlot,backSlot,under,flipHand,holdHand }
 * @param handAnchor { flip:{x,y}, hold:{x,y} } 入场结束时的静置手锚点（相对 veil），倒放的起点
 */
export function playCoverExit({ veil, coverCopy, introCopy, spreadCopy, fromRect, targetRect, dom, handAnchor, onFinish }) {
  const { bg, bookHost, coverSlot, backSlot, under, flipHand, holdHand } = dom
  const reduce = matchMedia('(prefers-reduced-motion: reduce)').matches
  if (reduce || !coverCopy || !veil || !targetRect || !under || !spreadCopy || !flipHand || !holdHand) {
    onFinish?.()
    return () => {}
  }

  let cancelled = false
  const cleanups = []
  const cancel = () => {
    cancelled = true
    cleanups.splice(0).forEach(fn => { try { fn() } catch {} })
  }

  const vr = veil.getBoundingClientRect()
  const local = r => ({ left: r.left - vr.left, top: r.top - vr.top, width: r.width, height: r.height })
  const start = local(fromRect)
  const full = local(targetRect)
  const halfW = full.width / 2
  const closed = { left: full.left + halfW, top: full.top, width: halfW, height: full.height }
  const spine = full.left + halfW

  // 把入场层的静态内容摆成「入场结束态」：书停在右半页，硬壳已翻开(-180°)，
  // 左半＝背面简介、右半＝表单，双手停在静置锚点。幕保持不透明盖住幕后的封面页。
  Object.assign(coverCopy.style, { position: 'absolute', inset: '0', width: '100%', height: '100%', margin: '0' })
  coverSlot.replaceChildren(coverCopy)
  if (introCopy) {
    Object.assign(introCopy.style, { position: 'absolute', inset: '0', width: '100%', height: '100%', margin: '0' })
    backSlot.replaceChildren(introCopy)
  }
  Object.assign(spreadCopy.style, { position: 'absolute', inset: '0', width: '100%', height: '100%', margin: '0' })
  spreadCopy.querySelectorAll('.rest-hands,.edge,.ribbons').forEach(n => n.remove())
  under.replaceChildren(spreadCopy)
  Object.assign(under.style, {
    left: `${full.left}px`, top: `${full.top}px`, width: `${full.width}px`, height: `${full.height}px`,
    clipPath: `inset(0 0 0 ${halfW}px)`, opacity: '1',
  })
  backSlot.style.opacity = '1'
  Object.assign(bookHost.style, {
    left: `${closed.left}px`, top: `${closed.top}px`, width: `${closed.width}px`, height: `${closed.height}px`,
  })
  // 不再给 bookHost 写 filter（静态 drop-shadow 挂在 3D 容器上会拖慢退场合壳）。
  // 阴影由下面的 .entrance-shadow 独立层承担。
  const hard = bookHost.querySelector('.hardcover-rigid')
  hard.style.transform = 'rotateY(-180deg)'
  // 手停在入场归位的终点（静置锚点，左手已缩小压暗）。
  const lp = handAnchor?.flip, rp = handAnchor?.hold
  const flipRest = lp ? `translate(${lp.x}px,${lp.y}px) rotate(0deg) scale(.86)` : null
  const holdRest = rp ? `translate(${rp.x}px,${rp.y}px) rotate(0deg)` : null

  // 左手合壳弧线：与入场完全同一条，p 由 1（左上，入场终点）→ 0（右上，入场起点），
  // 且与硬壳共用 eased 角度，手始终贴在自由缘上。阶段1 落点必须等于 grip[0]（左上）。
  const steps = easedSteps(48)
  const grip = steps.map(({ off, p }) => {
    const q = 1 - p                            // 倒放：角度进度由 1 → 0
    const ang = Math.PI * q
    const gx = spine + halfW * Math.cos(ang)
    const gy = closed.top + closed.height * .16 - Math.sin(ang) * closed.height * .10
    return { transform: `translate(${gx}px,${gy}px) rotate(${-18 * q}deg)`, offset: off }
  })
  const hardFrames = steps.map(({ off, p }) => ({ transform: `rotateY(${-180 * (1 - p)}deg)`, offset: off }))
  const flipEnd = grip[0].transform                // 左上角，合壳弧线的起点

  const run = async () => {
    // 1) 手从静置位回到翻页位（入场阶段 4 的逆）：左手放大提亮回左上、右手回扶书位。
    const holdX = closed.left + closed.width * .9
    const holdY = closed.top + closed.height * .82
    const holdEnd = `translate(${holdX}px,${holdY}px) rotate(0deg)`
    flipHand.style.visibility = 'visible'
    holdHand.style.visibility = 'visible'
    const handBack = []
    if (flipRest) handBack.push(flipHand.animate([
      { transform: flipRest, opacity: '.68' }, { transform: flipEnd, opacity: '1' },
    ], { duration: SETTLE, easing: 'cubic-bezier(.4,0,.2,1)', fill: 'forwards' }))
    if (holdRest) handBack.push(holdHand.animate([
      { transform: holdRest }, { transform: holdEnd },
    ], { duration: SETTLE, easing: 'cubic-bezier(.4,0,.2,1)', fill: 'forwards' }))
    cleanups.push(() => handBack.forEach(a => a.cancel()))
    await Promise.all(handBack.map(a => a.finished)).catch(() => {})
    if (cancelled) return
    if (flipRest) { flipHand.style.transform = flipEnd; flipHand.style.opacity = '1' }
    if (holdRest) holdHand.style.transform = holdEnd
    handBack.forEach(a => a.cancel())
    await wait(180 * SLOW)
    if (cancelled) return

    // 2) 双手合上硬壳（入场阶段 3 的逆）：rotateY -180 → 0，左手沿弧线从左上回到右上，
    //    硬壳与手共用 eased 角度，始终咬合；背面简介与右半表单随翻过中线淡出，阴影收回。
    const timing = { duration: TURN, easing: 'linear', fill: 'forwards' }
    const hardTurn = hard.animate(hardFrames, timing)
    const handTurn = flipHand.animate(grip, timing)
    const backOut = backSlot.animate([
      { opacity: 1, offset: 0 }, { opacity: 0, offset: .5 }, { opacity: 0, offset: 1 },
    ], timing)
    const underOut = under.animate([
      { opacity: 1, offset: 0 }, { opacity: 0, offset: .5 }, { opacity: 0, offset: 1 },
    ], timing)
    // 与入场同款：独立阴影 div 做 transform/opacity 动画，不用逐帧 filter 重绘整本书。
    const shadowEl = document.createElement('i')
    shadowEl.className = 'entrance-shadow'
    bookHost.insertBefore(shadowEl, hard)
    shadowEl.style.cssText = 'transform:translate(0,2px) scale(1);opacity:.6'
    const shadow = shadowEl.animate([
      { transform: 'translate(0,2px) scale(1)', opacity: '.6', offset: 0 },
      { transform: `translate(${-halfW * .16}px, ${closed.height * .05}px) scale(1.06)`, opacity: '.9', offset: .5 },
      { transform: 'translate(0,0) scale(1)', opacity: '.55', offset: 1 },
    ], timing)
    const motions = [hardTurn, handTurn, backOut, underOut, shadow]
    cleanups.push(() => { motions.forEach(a => a.cancel()); shadowEl.remove() })
    for (const a of motions) a.startTime = document.timeline.currentTime

    // exitPause 只对退场合壳生效（不影响入场），供逐帧检查；正式链接不带。
    const freeze = DEV ? Number(new URLSearchParams(location.search).get('exitPause')) : 0
    if (freeze > 0 && freeze < 1) setTimeout(() => {
      for (const a of motions) { a.pause(); a.currentTime = TURN * freeze }
    }, 40)

    await hardTurn.finished.catch(() => {})
    if (cancelled) return
    hard.style.transform = 'rotateY(0deg)'
    backSlot.style.opacity = '0'
    under.style.opacity = '0'
    flipHand.style.transform = grip[grip.length - 1].transform
    // 固化阴影 div 终点（cancel 后靠 inline 维持），不写 filter。
    shadowEl.style.cssText = 'transform:translate(0,0) scale(1);opacity:.55'
    motions.forEach(a => a.cancel())

    // 3) 双手淡出（入场阶段 2 的逆），只剩合上的书。
    const out = [
      flipHand.animate([{ opacity: 1 }, { opacity: 0 }], { duration: HANDS, fill: 'forwards' }),
      holdHand.animate([{ opacity: 1 }, { opacity: 0 }], { duration: HANDS, fill: 'forwards' }),
    ]
    cleanups.push(() => out.forEach(a => a.cancel()))
    await Promise.all(out.map(a => a.finished)).catch(() => {})
    if (cancelled) return
    // 必须先固化再 cancel：否则 forwards 一撤销，opacity 回退到 inline 的 1（左手）
    // 与 CSS 默认（右手），书飞回封面途中两只手会悬空重现——正是截图里的现象。
    flipHand.style.opacity = '0'
    holdHand.style.opacity = '0'
    flipHand.style.visibility = 'hidden'
    holdHand.style.visibility = 'hidden'
    out.forEach(a => a.cancel())

    // 4) 书飞回封面原位、尺寸还原（入场阶段 1 的逆）；到此恰好是封面页的静态画面。
    const fly = bookHost.animate([
      { left: `${closed.left}px`, top: `${closed.top}px`, width: `${closed.width}px`, height: `${closed.height}px` },
      { left: `${start.left}px`, top: `${start.top}px`, width: `${start.width}px`, height: `${start.height}px` },
    ], { duration: FLY, easing: 'cubic-bezier(.22,.8,.24,1)', fill: 'forwards' })
    cleanups.push(() => fly.cancel())
    // exitFlyPause 只对退场飞回生效（不影响入场的 flyPause），检查书飞回途中是否误显双手。
    const exitFlyPause = DEV ? Number(new URLSearchParams(location.search).get('exitFlyPause')) : 0
    if (exitFlyPause > 0 && exitFlyPause < 1) setTimeout(() => {
      fly.pause(); fly.currentTime = FLY * exitFlyPause
    }, 40)
    await fly.finished.catch(() => {})
    if (cancelled) return
    fly.cancel()

    onFinish?.()
  }

  run().catch(err => {
    console.warn('封面退场中断', err)
    if (!cancelled) onFinish?.()
  })
  return cancel
}
