<script setup>
import { ref, computed, onBeforeUnmount, onMounted } from 'vue'
import * as api from './api'

const props = defineProps({ draft: { type: Object, default: null }, person: { type: Object, default: null } })
const emit = defineEmits(['close', 'notice', 'saved'])

const status = ref(null)
const err = ref('')
const busy = ref('')
const camOn = ref(!!(props.draft && props.draft.camera))

const model = computed(() => status.value?.tracking || null)
const ready = computed(() => !!(status.value && status.value.player_ready))

async function close() {
  emit('close')
}

async function toggle() {
  camOn.value = !camOn.value
  if (props.draft) props.draft.camera = camOn.value
  if (props.person) {
    busy.value = 'save'
    try {
      await api.deskpetConfig({ persona_id: props.person.id, source: 'livliv', character: status.value?.character, camera: camOn.value })
      status.value = await api.deskpetStatus(props.person.id)
      window.dispatchEvent(new Event('nanxun:deskpet'))
      emit('saved')
      emit('notice', camOn.value ? '已开启：回到「往来信笺」，ta 会跟着你的脸转头。' : '已关掉跟脸。')
    } catch (e) { err.value = '没写回去：' + (e?.message || e) }
    busy.value = ''
  } else {
    emit('notice', camOn.value ? '已记下：让 ta 跟着你的脸。建号后生效。' : '已关掉跟脸。')
  }
}

onMounted(async () => {
  busy.value = 'load'
  try {
    status.value = props.person ? await api.deskpetStatus(props.person.id) : await api.deskpetStatus()
    if (props.person) camOn.value = !!status.value?.camera
  } catch (e) { err.value = '读不到桌宠状态：' + (e?.message || e) }
  busy.value = ''
})
onBeforeUnmount(() => {})
</script>

<template>
  <div class="overlay" role="dialog" aria-modal="true" @click.self="close">
    <div class="pane">
      <header class="pane-h">
        <span class="kicker">CAMERA / 镜头与追踪</span>
        <button class="link" @click="close">收起 ×</button>
      </header>
      <h2>让 ta 看着你</h2>
      <p class="note">打开摄像头后，桌宠会跟着你的脸转头。画面只在本机算，不上传。</p>

      <dl class="kv">
        <dt>桌宠播放器</dt><dd>{{ ready ? '已就绪' : '缺文件' }}</dd>
        <dt>人脸模型</dt><dd>{{ model ? (model.ready ? '已就位' : '缺 face_landmarker.task') : '未检测' }}</dd>
        <dt>摄像头</dt><dd>{{ camOn ? '开' : '关' }}</dd>
      </dl>
      <p v-if="model && !model.ready" class="warn">{{ model.hint || '把 mediapipe 模型放进 backend/static/livliv/mediapipe/' }}</p>

      <div class="cam-box">
        <p class="cam-idle">{{ camOn ? '镜头由书虫本体持有，回到「往来信笺」就会亮起。' : '镜头关着' }}</p>
      </div>

      <div class="actions">
        <button class="primary" @click="toggle">{{ camOn ? '别跟着我了' : '让 ta 跟着我' }}</button>
        <button class="secondary" @click="close">先不设</button>
      </div>
      <p v-if="err" class="warn">{{ err }}</p>
      <p class="note small">追踪只在「挑选书虫形象」里开关；收起后由书虫自己接管镜头，别处不再提供开关。</p>
    </div>
  </div>
</template>

<style scoped>
.overlay{position:fixed;inset:0;background:rgba(30,26,20,.45);display:grid;place-items:center;z-index:60}
.pane{width:min(34rem,92vw);max-height:88vh;overflow:auto;background:#fbf7ec;border:1px solid rgba(120,104,74,.4);box-shadow:0 18px 50px rgba(0,0,0,.25);padding:1.5rem 1.7rem}
.pane-h{display:flex;justify-content:space-between;align-items:baseline}
.kicker{font-size:.72rem;letter-spacing:.18em;color:#8d7f63}
h2{font-size:1.5rem;margin:.5rem 0 .3rem;font-weight:500}
.kv{display:grid;grid-template-columns:7rem 1fr;gap:.25rem .8rem;margin:.8rem 0;font-size:.9rem}
.kv dt{color:#8d7f63}
.cam-box{position:relative;aspect-ratio:4/3;background:#1c1a17;display:grid;place-items:center;margin:.6rem 0}
.cam-box video{width:100%;height:100%;object-fit:cover;transform:scaleX(-1)}
.cam-idle{position:absolute;color:#cfc6b2;font-size:.9rem}
.actions{display:flex;gap:.6rem;margin-top:.7rem}
.warn{color:#8a4b32;font-size:.86rem}
.note{color:#6f6653;font-size:.9rem}
.small{font-size:.8rem}
</style>
