<script setup>
import { ref, watch, onMounted, onBeforeUnmount } from 'vue'
import { deskpetStatus } from './api'
import { attach, detach, pointer, setTracking } from './petBus'
const props = defineProps({ person: Object, settings: Object, calling: Boolean, prefetched: Object })
const pet = ref(null)
const failed = ref('')
const pending = ref(true)
const cache = new Map()
const frameEl = ref(null)
const petCam = ref(false)
function onMove(e) {
  if (!pet.value || petCam.value) return
  const f = frameEl.value
  if (!f) return
  const r = f.getBoundingClientRect()
  if (!r.width) return
  pointer(
    (e.clientX - (r.left + r.width / 2)) / (r.width * .75),
    (e.clientY - (r.top + r.height * .35)) / (r.height * .75)
  )
}
async function load() {
  if (!props.person?.id) { pending.value = false; return }
  const key = String(props.person.id)
  // 预热/缓存只用来先顶住画面；摄像头状态一定以后端为准。
  // 否则关掉追踪后，预热里那份带 ?cam=1 的旧地址还会被复用，书虫就自己又把摄像头打开了。
  const seed = cache.get(key) || (props.prefetched && props.prefetched.player_ready ? props.prefetched : null)
  if (seed) { pet.value = seed; petCam.value = !!seed.camera; pending.value = false }
  else pending.value = true
  try {
    const st = await deskpetStatus(key)
    petCam.value = !!(st && st.camera)
    pet.value = st && st.kind === 'livliv' && st.player_ready ? st : null
    cache.set(key, pet.value)
    failed.value = pet.value ? '' : '这一只还没有形象包，先放着样稿。'
  } catch (err) {
    pet.value = null
    failed.value = `形象包读取失败：${err.message || err}`
  } finally {
    pending.value = false
  }
}
function refresh(){ cache.clear(); failed.value=''; pet.value=null; load() }
onMounted(() => { load(); window.addEventListener('mousemove', onMove); window.addEventListener('nanxun:deskpet', refresh) })
onBeforeUnmount(() => { window.removeEventListener('mousemove', onMove); window.removeEventListener('nanxun:deskpet', refresh); detach() })
watch(pet, (p) => {
  if (!p) { detach(); return }
  attach(p.character || String(props.person?.id || ''))
  setTracking(!!p.camera)
})
watch(petCam, (on) => setTracking(!!on))
watch(() => props.person?.id, load)
</script>
<template>
 <section class="leaf habitat" aria-label="书虫活动区">
  <small class="kicker">NANXUN　/　THE READING ROOM</small>
  <header><small>第 六 章　·　尺 素 相 谈</small><h1>书虫小筑</h1><p>{{calling?'隔卷听声，亦如相见。':'一页寄信，一页相陪。'}}</p></header>
  <div class="terrarium" :class="{listening:calling}">
   <div class="ground"></div>
   <div class="wander">
    <div class="figure" :style="{opacity:Math.max(.08,(settings?.['透明度']??100)/100),scale:Math.max(.4,Math.min(1.6,(settings?.['缩放']??100)/100))}">
     <span v-if="pending" class="pet-wait" aria-hidden="true"></span>
     <iframe ref="frameEl" v-else-if="pet" class="pet-frame" :src="pet.url" :title="(person?.name||'书虫')+'的桌宠形象'"
             scrolling="no" frameborder="0" allow="autoplay; fullscreen" />
     <img v-else-if="person?.picture" :src="person.picture" :alt="person.name+'的书虫形象'">
     <svg v-else viewBox="0 0 180 158" role="img" aria-label="伏在翻开的小书上的青玉色书虫">
      <ellipse cx="88" cy="139" rx="70" ry="7" fill="#142e37" opacity=".32"/>
      <path d="M13 118Q51 103 88 119q43-21 80-14l-8 27q-39-5-70 9-36-13-72-5z" fill="#c69b62" stroke="#344e45" stroke-width="3"/>
      <path d="M13 113q38-13 76 6 31-21 78-19l-8 25q-39-1-70 12-38-13-70-10z" fill="#f1dfad" stroke="#786e4c" stroke-width="2"/>
      <g fill="#90b6a0" stroke="#31594c" stroke-width="2.4"><ellipse cx="123" cy="102" rx="18" ry="12" transform="rotate(-16 123 102)"/><ellipse cx="105" cy="102" rx="19" ry="15"/><ellipse cx="85" cy="98" rx="19" ry="18"/><ellipse cx="70" cy="83" rx="21" ry="24"/>
      <path d="M46 68q-18-37-26-24m45 17q4-32 15-31" fill="none" stroke-linecap="round"/><ellipse cx="54" cy="74" rx="28" ry="24" fill="#c3d4aa"/></g>
      <g fill="#293e37"><circle cx="43" cy="73" r="2.6"/><circle cx="61" cy="71" r="2.6"/></g><path d="M48 81q6 5 11-1" fill="none" stroke="#59634c" stroke-width="2"/>
     </svg>
    </div>
   </div>
  </div>
  <div class="caption"><b>{{person?.name}}</b><small>{{calling?'传音页相伴':'信页相伴'}}　·　{{pet?'LivLiv 桌宠':(person?.picture?'我的图':'样稿书虫')}}</small></div>
  <p v-if="failed" class="hint">{{failed}}</p>
 </section>
</template>
<style scoped>
.habitat{display:flex;flex-direction:column;gap:.85rem;overflow:hidden}.habitat header{text-align:center;margin:auto 0 0}.habitat header small,.plate{letter-spacing:.2em;font: .72rem var(--serif)}.habitat h1{font:500 2.5rem var(--serif);letter-spacing:.13em;margin:.5rem 0}.habitat p{font:1rem var(--serif);color:#6a715e;margin:.35rem 0}
.terrarium{height:54%;min-height:13rem;position:relative;isolation:isolate;overflow:visible;border:0;background:none;box-shadow:none}.ground{position:absolute;left:50%;bottom:5%;width:min(30%,9rem);height:1.6rem;transform:translateX(-50%);border-radius:50%;background:radial-gradient(ellipse at center,#3c4a3a33,#3c4a3a00 70%);filter:blur(1px)}
.wander{position:absolute;width:min(52%,15.5rem);height:84%;bottom:8%;left:50%;margin-left:min(-26%,-7.75rem);animation:amble 16s ease-in-out infinite alternate}.figure{width:100%;height:100%;transform-origin:center bottom;animation:breathe 3s ease-in-out infinite alternate}
.figure>img,.figure>svg{width:100%;height:100%;object-fit:contain}
/* 桌宠窗口：页内按书页比例给一个稳定的框，最小 260×340 左右，避免形象被压扁 */
.pet-wait{display:block;width:36%;aspect-ratio:1;margin:38% auto;border-radius:50%;background:radial-gradient(#8a9a8a22,#8a9a8a06 70%);animation:wait 1.6s ease-in-out infinite alternate}
@keyframes wait{to{opacity:.35}}
.pet-frame{display:block;width:100%;height:100%;border:0;background:transparent;pointer-events:none;filter:drop-shadow(0 .5rem .7rem #3f4a3a1f)}
.listening .wander{animation-play-state:paused}.plate{position:absolute;left:5%;bottom:4%;color:#dfd7b6;font-size:.58rem}.caption{text-align:center;margin:0 0 auto}.caption b{display:block;font:1.3rem var(--serif)}.caption small{font-size:.72rem}.hint{font-size:.72rem;color:#8a6d45;text-align:center}
@keyframes amble{to{transform:translateX(9%)}}@keyframes breathe{to{transform:translateY(-2.5%) rotate(-2deg)}}@media(prefers-reduced-motion:reduce){.wander,.figure{animation:none}}
</style>
