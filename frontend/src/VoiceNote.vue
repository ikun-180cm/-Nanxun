<script setup>
import {ref,onBeforeUnmount} from 'vue'
const emit=defineEmits(['send','notice'])
const state=ref('idle'),duration=ref(0),source=ref('')
let recorder,stream,clock,epoch=0
function release(){clearInterval(clock);stream?.getTracks().forEach(t=>t.stop());stream=null}
function cancel(){epoch++;if(recorder){recorder.onstop=null;recorder.onerror=null;if(recorder.state!=='inactive')recorder.stop();recorder=null}release();source.value='';state.value='idle'}
async function start(){
 const token=++epoch;state.value='asking'
 try{
  if(!navigator.mediaDevices?.getUserMedia||!window.MediaRecorder)throw Error()
  const s=await navigator.mediaDevices.getUserMedia({audio:true})
  if(token!==epoch){s.getTracks().forEach(t=>t.stop());return}
  stream=s;const r=recorder=new MediaRecorder(s,{audioBitsPerSecond:32000}),chunks=[]
  r.ondataavailable=e=>{if(e.data.size)chunks.push(e.data)}
  r.onerror=()=>{cancel();emit('notice','录音中断，请检查麦克风。')}
  r.onstop=async()=>{
   release();if(token!==epoch)return
   state.value='saving';const blob=new Blob(chunks,{type:r.mimeType})
   if(!blob.size||blob.size>256000){cancel();emit('notice','这封音笺未能保存，请重录一段较短的声音。');return}
   const reader=new FileReader()
   reader.onload=()=>{if(token===epoch){source.value=reader.result;state.value='ready'}}
   reader.onerror=()=>{if(token===epoch){cancel();emit('notice','音笺读取失败。')}}
   reader.readAsDataURL(blob)
  }
  duration.value=0;state.value='recording';const begin=Date.now();r.start()
  clock=setInterval(()=>{duration.value=Math.min(20,Math.ceil((Date.now()-begin)/1000));if(duration.value>=20)stop()},200)
 }catch{if(token===epoch){cancel();emit('notice','无法录音：请检查麦克风、站点权限及录音支持。')}}
}
function stop(){if(recorder?.state==='recording'){duration.value=Math.max(1,duration.value);state.value='saving';recorder.stop();clearInterval(clock)}}
onBeforeUnmount(cancel)
</script>
<template>
 <button class="sound-btn" type="button" :aria-expanded="state!=='idle'" @click="state==='idle'?state='offer':cancel()">音笺</button>
 <div v-if="state!=='idle'" class="voice-slip" aria-live="polite">
  <span v-if="state==='offer'">录一封声音来信，最多二十秒。仅保存在本机。</span>
  <span v-else-if="state==='asking'">正在等待麦克风授权…</span>
  <span v-else-if="state==='recording'">正在录音　{{duration}} / 20 秒</span>
  <span v-else-if="state==='saving'">正在封装音笺…</span>
  <audio v-else controls :src="source" aria-label="试听音笺"></audio>
  <div class="actions"><button v-if="state==='offer'" type="button" @click="start">开始录音</button><button v-if="state==='recording'" type="button" @click="stop">结束录音</button><button v-if="state==='ready'" type="button" @click="emit('send',{kind:'voice',audio:source,seconds:duration},cancel)">寄出音笺</button><button type="button" @click="cancel">取消</button></div>
 </div>
</template>
<style scoped>
.sound-btn{grid-column:2;grid-row:1;font-family:var(--serif);color:#47675c;background:#e4e8d9}.voice-slip{grid-column:1/-1;background:#efe8d4;border-left:2px solid #ab915c;padding:.7rem;font-size:.84rem}.voice-slip .actions{margin-top:.5rem}.voice-slip audio{width:100%;height:2rem}
</style>
