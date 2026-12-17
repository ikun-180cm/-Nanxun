<script setup>
import { computed } from 'vue'
import yuebai from './assets/hands/yuebai.png'
import feihong from './assets/hands/feihong.png'
import oushe from './assets/hands/oushe.png'
import wuqing from './assets/hands/wuqing.png'

// 袖色跟着书套走：0 月白 / 1 绯红 / 2 藕荷 / 3 雾青。
// 四张是同一姿势的立绘（右手伸进来捏住页角），只有衣料颜色不同。
const props = defineProps({
  tone: Number,
  // 'left' 放在书左缘、'right' 放在书右缘；两侧靠水平镜像共用同一张图。
  side: { type: String, default: 'right' },
  // 静置（一直搭在书边上）时缩小、压暗，避免抢正文。
  rest: { type: Boolean, default: false },
})
const TONES = [yuebai, feihong, oushe, wuqing]
// 四张立绘的捏合指尖在图里的高度不同（月白约27%、绯红17%、藕荷20%、雾青41%），
// 而锚点统一按指尖落在书页角来算：CSS 原来写死 30% 只对月白准。
// 这里按色调给指尖高度，让 transform-origin / translate 都对准各自的指尖，
// 四色翻页时才都能捏住页角。数值是各图指尖相对图高的百分比（以月白30%为基准微调）。
const FINGER_Y = [30, 19.9, 26, 43.8]
const toneIdx = computed(() => ((Number(props.tone) || 0) % 4 + 4) % 4)
const src = computed(() => TONES[toneIdx.value])
const fingerY = computed(() => FINGER_Y[toneIdx.value])
// 袖子朝向哪个边在外，由这个常量决定：'left' 或 'right'。
// 想两只手袖子整体换个边，只改这一行，其它（尺寸/透明度/翻页选边）都不用动。
const MIRROR_SIDE = 'left'
const mirror = computed(() => props.side === MIRROR_SIDE)
</script>

<template>
  <!-- 翻页时伸进来的手。位移与旋转由 paperTurn.js 的 WAAPI 关键帧驱动，
       这里只负责“哪只手、什么袖色、锚点在哪”。 -->
  <div class="palm-anchor turning" :class="{ resting: rest }" aria-hidden="true">
    <div class="hand-plane" :class="{ 'is-mirror': mirror }" :style="{ '--fy': fingerY + '%' }">
      <img :src="src" alt="" draggable="false" />
      <span class="pinching-thumb" aria-hidden="true"></span>
    </div>
  </div>
</template>

<style scoped>
.palm-anchor{position:absolute;left:0;top:0;width:0;height:0;pointer-events:none;z-index:4;
  transition:opacity .45s ease}
/* 静置：两只手一直搭在书边，缩小压暗，只留“有人在这里”的存在感 */
.palm-anchor.resting{opacity:.68}
.palm-anchor.resting .hand-plane{width:clamp(215px,19vw,340px);
  filter:blur(.3px) saturate(.94)}
/* 锚点落在指尖上：paperTurn 给的 translate 会把指尖送到页角，
   旋转也绕指尖发生，看起来才像捏住纸角在掀。
   整张立绘顺时针转 90°：手指朝上、袖子往下，像从桌沿下伸上来捏页角。 */
.hand-plane{position:absolute;left:0;top:0;width:clamp(250px,22vw,395px);
  /* --fy 由脚本按色调注入指尖高度；translate 的 y 取负，和 origin 对齐才钉得住页角 */
  transform:translate(-2.8%,calc(-1 * var(--fy,30%))) rotate(90deg);
  transform-origin:2.8% var(--fy,30%);will-change:transform;
  /* 袖子往画面外淡出，避免在书页上摊成一块布 */
  -webkit-mask-image:linear-gradient(96deg,#000 34%,rgba(0,0,0,.62) 58%,transparent 86%);
  mask-image:linear-gradient(96deg,#000 34%,rgba(0,0,0,.62) 58%,transparent 86%)}
/* 放在右缘时整只手水平镜像：袖口改朝左下出画，左右两只手的袖子方向因此对调；
   translate 的 x 同时取反，指尖因此仍钉在原锚点。 */
.hand-plane.is-mirror{transform:scaleX(-1) translate(2.8%,calc(-1 * var(--fy,30%))) rotate(90deg)}
.hand-plane img{display:block;width:100%;height:auto;user-select:none;-webkit-user-drag:none;
  filter:drop-shadow(0 14px 26px #3a2a1f30)}
/* 给 paperTurn 的 pinching-thumb 关键帧留个落点（目前只做很轻的挤压） */
.pinching-thumb{position:absolute;left:4%;top:var(--fy,29%);width:6%;height:10%;
  transform-origin:50% 0;pointer-events:none}
</style>
