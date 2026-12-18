<script setup>
/** 冷启动预热闸门：LLM / 语音服务在后台热身时，先挡住对话与传音，其余功能不受影响。
 *  倒计时是估算值（后端实测冷启动合计约 70 秒），有 100 秒硬超时兜底，
 *  避免后端状态异常时把用户永久锁在门外。
 */
import { ref, computed, onMounted, onBeforeUnmount } from 'vue'
import * as api from './api'

const props = defineProps({ compact: Boolean })
const emit = defineEmits(['ready'])

const running = ref(false)
const seconds = ref(0)
const step = ref('')
let timer = 0
let poll = 0
let startedAt = 0
const MAX_WAIT = 100

const stepLabel = computed(() => {
  const s = step.value || ''
  if (/大模型|LLM/.test(s)) return 'LLM 预热中'
  if (/语音|TTS|合成/.test(s)) return 'voice 服务预热中'
  if (/情绪/.test(s)) return '情绪模型预热中'
  if (/记忆|向量|知识库/.test(s)) return '记忆预热中'
  return '服务预热中'
})

const mmss = computed(() => {
  const s = Math.max(0, seconds.value)
  return `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`
})

async function check() {
  try {
    const st = await api.warmupStatus()
    step.value = st.step || ''
    if (st.running) {
      if (!startedAt) startedAt = Date.now()
      const elapsed = Math.floor((Date.now() - startedAt) / 1000)
      seconds.value = Math.max(0, MAX_WAIT - elapsed)
      running.value = true
      return
    }
    // 不在预热中 → 放行（含 done=true 与从未预热两种情况）
    running.value = false
    emit('ready')
    clearInterval(poll); poll = 0
    clearInterval(timer); timer = 0
  } catch {
    // 后端没起 / 接口异常：不拦用户，放行
    running.value = false
    emit('ready')
    clearInterval(poll); poll = 0
    clearInterval(timer); timer = 0
  }
}

onMounted(() => {
  check()
  poll = setInterval(check, 2000)
  timer = setInterval(() => { if (running.value && seconds.value > 0) seconds.value-- }, 1000)
})
onBeforeUnmount(() => { clearInterval(poll); clearInterval(timer) })
</script>

<template>
  <div v-if="running" class="warmup-gate" :class="{ compact }">
    <p class="gate-line">
      <span class="spin" aria-hidden="true">✦</span>
      {{ stepLabel }}，预计：{{ mmss }}
    </p>
    <p class="gate-note">为了效果更好，请耐心等待。预热完成前暂不能对话或传音，其它功能可正常使用。</p>
  </div>
</template>

<style scoped>
.warmup-gate{
  margin:10px 0;padding:12px 16px;border-radius:12px;
  background:linear-gradient(135deg,#e9f0e6f2,#f6efe2f2);
  border:1px solid #c9d6c0;color:#3d4b3a;
}
.gate-line{margin:0;font-weight:600;font-size:15px;letter-spacing:.02em}
.gate-note{margin:6px 0 0;font-size:12px;opacity:.8}
.compact{padding:8px 12px}
.compact .gate-note{display:none}
.spin{display:inline-block;animation:spin 1.8s linear infinite;color:#6f8a5e;margin-right:4px}
@keyframes spin{to{transform:rotate(360deg)}}
</style>
