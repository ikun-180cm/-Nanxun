<script setup>
import {computed,ref,onBeforeUnmount,onMounted,watch} from 'vue'
import CaptureWizard from './CaptureWizard.vue'
import TrackingDialog from './TrackingDialog.vue'
import {characters,scanCharacters,deskpetImage,deskpetImport,cloneUpload,cloneJob,clonePreview,cloneFileUrl,cloneSave,
        createPersona,listPersonas,importText,importJob,importDistill,personaDetail,currentVoice} from './api'
const props=defineProps({book:Object,page:Number,person:Object}),emit=defineEmits(['next','finish','back','notice'])
function charCover(id){return '/api/deskpet/characters/cover-small/'+encodeURIComponent(id)+'.webp'}
const d=computed(()=>props.book.draft),err=ref(''),capture=ref(false),running=ref([]),simulate=ref(false),timers=new Set()
const capOpen=ref(false)
/* 当前人物的建档模式：prompt（人物小传）只出风格，不出 facts / 原话样例。
   两根进度条据此置灰并标注，避免让人误以为蒸馏失败。 */
const personaMode=ref('')
const trackOpen=ref(false)
function onCaptureDone(r){
  d.value.personaId=r.personaId||d.value.personaId
  const rows=String(r.text||'').split('\n').filter(Boolean)
  if(rows.length) d.value.lines=rows.slice(-40).join('\n')
  loadStats()
  capOpen.value=false
  emit('notice','文本已归档，进度条已更新；你可以继续校对或翻页。')
}
const names=['说话风格','他记得的事','原话样例','音色克隆']
/* prompt 模式：index 1/2 天生不产出，置灰并注明原因 */
const noCorpus=computed(()=>personaMode.value==='prompt')
const barHint=(i)=>noCorpus.value&&(i===1||i===2)?'人物小传模式不产出：事实 / 原话样例来自聊天记录':''
const barClass=(i)=>noCorpus.value&&(i===1||i===2)?'na':''
// 音色克隆：每位人物各存一条，上传 → 自动选参考段 → 任意文本试听 → 绑到 ta 身上
const cloneFile=ref(null),cloneBusy=ref(false),cloneMsg=ref(''),cloneJobId=ref(''),
      cloneJobData=ref(null),cloneText=ref('今天有点累，不过见到你就好多了。'),previewUrl=ref('')
function pickCloneFile(e){cloneFile.value=e.target.files?.[0]||null;cloneMsg.value=cloneFile.value?`已选 ${cloneFile.value.name}`:''}
async function pollClone(id){
  for(let i=0;i<60;i++){
    const j=await cloneJob(id);cloneJobData.value=j
    if(j.status==='done'){cloneMsg.value='参考段已自动选好，可以试听或直接保存。';return j}
    if(j.status==='failed'){cloneMsg.value=`分析失败：${j.error||'未知原因'}`;return j}
    cloneMsg.value=`正在分析（${j.progress||0}%）：${j.stage||''}`
    await new Promise(r=>setTimeout(r,1500))
  }
  cloneMsg.value='分析超时，稍后可在克隆任务里看。';return null
}
async function startClone(){
  if(!cloneFile.value)return emit('notice','先选一段参考录音')
  cloneBusy.value=true;cloneMsg.value='正在上传…'
  try{
    const pid=await ensurePersona()
    const r=await cloneUpload(cloneFile.value,pid)
    cloneJobId.value=r.job_id||r.id
    if(!cloneJobId.value)throw new Error('后端没回任务号')
    await pollClone(cloneJobId.value)
  }catch(e){cloneMsg.value=`上传失败：${e.message||e}`}
  cloneBusy.value=false
}
async function previewClone(){
  if(!cloneJobId.value)return
  cloneMsg.value='正在合成试听…'
  try{
    const r=await clonePreview(cloneJobId.value,cloneText.value)
    previewUrl.value=cloneFileUrl(cloneJobId.value,r.file||'preview.wav')
    cloneMsg.value=`试听已生成${r.similarity?`，相似度 ${(r.similarity*100).toFixed(0)}%`:''}。`
  }catch(e){cloneMsg.value=`试听失败：${e.message||e}`}
}
async function saveClone(){
  if(!cloneJobId.value)return
  cloneMsg.value='正在保存…'
  try{
    // 一定是「这个人」的声音：没建档就先按署名建，避免挂到别人名下。
    const pid=await ensurePersona()
    d.value.personaId=pid
    const r=await cloneSave(cloneJobId.value,{
      persona_id:pid,activate:true,
      name:`${d.value.name||'ta'} 的声音`})
    d.value.scores[3]=100
    cloneMsg.value=r.message||`已存为「${r.name||d.value.name+' 的声音'}」，往后 ta 就用这个声音说话。`
  }catch(e){cloneMsg.value=`保存失败：${e.message||e}`}
}
const duplicate=computed(()=>props.book.people.some(x=>x.name===d.value.name.trim()&&String(x.id)!==String(d.value.personaId||'')))
const valid=computed(()=>!!d.value.name.trim() && !duplicate.value)
const source=ref('prompt'),subBusy=ref(false),subMsg=ref(''),fileText=ref('')
const promptDrag=ref(false)
function reset(){if(!running.value.length)d.value.scores=[0,0,0,0]}
/* 三种输入：人物小传 / 聊天记录文件 / 微信采集，一次只用一种。 */
function pickFile(e){
  const f=e.target.files?.[0]
  d.value.file=f?.name||''
  fileText.value=''
  if(!f)return
  const rd=new FileReader()
  rd.onload=()=>{fileText.value=String(rd.result||'');subMsg.value=`已读入 ${fileText.value.split('\n').length} 行`}
  rd.onerror=()=>{subMsg.value='这个文件读不出来，换 txt 试试。'}
  rd.readAsText(f)
}
/* 把 txt 拖进「提示词 / 人物小传」窗口：读出文本直接填进去。
   只认纯文本，避免误拖 zip / 图片进来看不懂的乱码。 */
function isTextFile(f){
  const n=(f?.name||'').toLowerCase()
  return n.endsWith('.txt') || (f?.type||'').startsWith('text/')
}
function dropPrompt(e){
  promptDrag.value=false
  const f=e.dataTransfer?.files?.[0]
  if(!f)return
  if(!isTextFile(f)){subMsg.value='请把 .txt 文本文件拖进来。';return}
  const rd=new FileReader()
  rd.onload=()=>{
    // 去掉 UTF-8 BOM（Windows 记事本常带），否则第一行的「#」会显示成乱码方块
    const text=String(rd.result||'').replace(/^\uFEFF/,'')
    d.value.prompt=text
    subMsg.value=`已读入「${f.name}」：${text.split('\n').length} 行，${text.length} 字。`
  }
  rd.onerror=()=>{subMsg.value='这个文件读不出来，换 txt 试试。'}
  rd.readAsText(f,'UTF-8')
}
async function ensurePersona(extra={}){
  const name=(d.value.name||'').trim()
  if(d.value.personaId && String(d.value.personaId)!=='0'){
    try{
      /* 回收站里的人按 id 仍查得到，但已不在正常名单里；
         必须先确认它还在名单中，否则会拿已删除的档案去绑声音。 */
      const list=await listPersonas()
      const rows=Array.isArray(list)?list:(list.items||[])
      if(!rows.some(x=>String(x.id)===String(d.value.personaId))) d.value.personaId=''
    }catch{ /* 名单拉不到就继续走后面的校验 */ }
  }
  if(d.value.personaId && String(d.value.personaId)!=='0'){
    try{
      const cur=await personaDetail(d.value.personaId)
      const curName=(cur?.persona||cur)?.name||''
      if(curName===name) return d.value.personaId
      /* 名字改了就是另一个人：不要拿旧档案接着写。 */
      d.value.personaId=''
    }catch{ d.value.personaId='' }
  }
  if(!name)throw new Error('先填「目标对象署名」，再传录音或采集')
  const p=await createPersona({name,relation:d.value.relation||'friend',gender:d.value.gender||'',mode:'blank',...extra})
  d.value.personaId=String(p.id||p.persona_id)
  d.value.scores=[0,0,0,0]
  emit('created',d.value.personaId)
  return d.value.personaId
}
async function openCapture(){
  try{ await ensurePersona(); capOpen.value=true }
  catch(err){ emit('notice',err.message||String(err)) }
}
async function loadStats(){
  try{
    const list=await listPersonas()
    const rows=Array.isArray(list)?list:(list.items||[])
    const me=rows.find(x=>String(x.id)===String(d.value.personaId))
    if(!me){
      /* 草稿指的是一个已进回收站/已不存在的人：清掉它，并把「已绑定」也撤回。
         这个人已经被彻底删掉了，界面不能再替他显示声音。 */
      d.value.personaId=''
      d.value.scores[3]=0
      personaMode.value=''
      return
    }
    /* 「说话风格」看的是蒸馏出来的人格档案，不是小传写没写；
       只有还没蒸馏过时才退回「写过小传 / 聊过天」。 */
    let style=''
    try{
      const det=await personaDetail(me.id)
      style=(det.speaking_style||'').trim()
      personaMode.value=String(det.mode||'')
    }catch{}
    d.value.scores[0]=style?Math.min(100,Math.max(30,Math.round(style.length/4))):(d.value.prompt&&d.value.prompt.trim()?60:0)
    const facts=Number(me.facts||0), ex=Number(me.examples||0)
    d.value.scores[1]=Math.max(0,Math.min(100,Math.round(facts/30*100)))
    d.value.scores[2]=Math.max(0,Math.min(100,Math.round(ex/50*100)))
    try{
      const v=await currentVoice(d.value.personaId)
      const prof=v?.profile||{}
      /* 必须按「这一位当前的实际状态」二选一：只置 100 不回 0 的话，
         删掉旧人物再新建，草稿里残留的 100 会让新人物一进来就显示「已绑定」。 */
      d.value.scores[3]=prof.is_clone?100:0
    }catch{ d.value.scores[3]=0 }
    return {facts,ex}
  }catch{}
}
async function submitDistill(){
  if(subBusy.value)return
  const text=source.value==='file'?fileText.value:(d.value.prompt||'').trim()
  if(!text)return emit('notice',source.value==='file'?'先选一个聊天记录文件':'先写一段人物小传。')
  subBusy.value=true;subMsg.value='正在建立档案…'
  try{
    /* 小传是「设定」，不是语料：必须写成 prompt 模式并原样存进 custom_prompt，
       否则会被当成聊天记录蒸馏掉，说话方式只剩几条泛化的事实。
       （聊天记录文件才走 blank + 蒸馏。） */
    const pid=await ensurePersona(source.value==='prompt'
      ? {mode:'prompt',custom_prompt:text} : {})
    subMsg.value='正在导入文本…'
    const j=await importText({text,persona_id:Number(pid),fmt:'plain'})
    // 后端返回的是 {job:{...},next:'...'}；早期也有直接回 job_id 的写法，两种都认。
    const jobId=String(j?.job?.id ?? j?.id ?? j?.job_id ?? '')
    if(!jobId)throw new Error('后端没回任务号')
    subMsg.value='正在切分对话…'
    for(let i=0;i<200;i++){
      // importJob 同样回的是 {job:{...}}；不解包的话 cur.status 永远是 undefined，
      // 会白转满 200 次（4 分钟）才往下走，看着就是「没动静」。
      const raw=await importJob(jobId)
      const cur=raw?.job||raw
      // 注意：这里绝不能写 scores[3]——那根是「音色克隆」进度条，
      // 导入进度把它推到 100 就会让界面误判成「已绑定声音」。
      // 导入阶段只更新文字提示，进度条留给蒸馏阶段驱动 scores[0]。
      subMsg.value=`导入中 ${cur.progress||0}%｜${cur.stage||cur.status||''}`
      if(cur.status==='done')break
      if(cur.status==='failed')throw new Error(cur.error||'导入失败')
      await new Promise(r=>setTimeout(r,1200))
    }
    subMsg.value='正在蒸馏…'
    await importDistill(jobId)
    for(let i=0;i<300;i++){
      const raw=await importJob(jobId)
      const cur=raw?.job||raw
      subMsg.value=`蒸馏中 ${cur.progress||0}%｜${cur.stage||cur.status||''}`
      d.value.scores[0]=Math.max(Number(d.value.scores[0]||0),Math.round(Number(cur.progress||0)))
      if(cur.status==='done')break
      if(cur.status==='failed')throw new Error(cur.error||'蒸馏失败')
      await new Promise(r=>setTimeout(r,1500))
    }
    await loadStats()
    subMsg.value = personaMode.value==='prompt'
      ? '蒸馏完成：小传已写进人设，说话风格已生成。事实与原话样例需聊天记录才能抽取。'
      : '蒸馏完成。'
    emit('notice', personaMode.value==='prompt'
      ? '蒸馏完成，'+(d.value.name||'ta')+'的小传已写进人设。'
      : '蒸馏完成，'+(d.value.name||'ta')+'的小传和原话都写进去了。')
  }catch(e){subMsg.value=`失败：${e.message||e}`}
  subBusy.value=false
}
function run(i){
  if(!valid.value || running.value.includes(i) || d.value.scores[i]===100)return
  running.value.push(i);d.value.scores[i]=0
  const t=setInterval(()=>{
    let n=Math.min(100,d.value.scores[i]+(i===3?8:15+i*3))
    if(i===1 && n>48 && simulate.value){n=-1;simulate.value=false}
    d.value.scores[i]=n
    if(n===100||n<0){clearInterval(t);timers.delete(t);running.value=running.value.filter(v=>v!==i)}
  },180);timers.add(t)
}
onBeforeUnmount(()=>timers.forEach(clearInterval))
const chars=ref([])
async function loadChars(){
  try{const r=await characters();chars.value=(r.items||r||[]).map(c=>({...c,name:c.name||c.title||c.id}))}
  catch{chars.value=[]}
}
onMounted(()=>{loadChars();loadStats()})
watch(()=>d.value.name,()=>loadStats())
async function scanChars(){
  err.value='正在扫盘…'
  try{const r=await scanCharacters();await loadChars();err.value=`扫到 ${r.scanned??chars.value.length} 个包，新导入 ${r.imported??0} 个。`}
  catch(e){err.value=`扫描失败：${e.message||e}`}
}
async function picture(f){
 if(!f)return
 if(!['image/jpeg','image/png','image/webp'].includes(f.type)||f.size>2*1024*1024){err.value='请选择小于 2 MB 的 JPG、PNG 或 WebP。';return}
 err.value='正在收这张图…'
 try{
  const r=await deskpetImage(f,d.value.personaId||'')
  d.value.picture=r.image||''
  d.value.pet='我的图'
  err.value=d.value.picture?'图已收进书虫形象。':'后端没有返回图片名。'
 }catch(e){err.value=`收图失败：${e.message||e}`}
}
async function zip(f){
 if(!f)return
 try{
  if(f.size>12*1024*1024)throw Error()
  const b=new Uint8Array(await f.arrayBuffer()), v=new DataView(b.buffer), dec=new TextDecoder('utf-8',{fatal:true})
  let end=b.length-22
  while(end>=Math.max(0,b.length-65557)&&v.getUint32(end,true)!==0x06054b50)end--
  if(end<0 || v.getUint32(end,true)!==0x06054b50)throw Error()
  let p=v.getUint32(end+16,true), count=v.getUint16(end+10,true)
  if(!count||count>1024)throw Error()
  for(let i=0;i<count;i++){
   if(v.getUint32(p,true)!==0x02014b50)throw Error()
   const n=v.getUint16(p+28,true), path=dec.decode(b.subarray(p+46,p+46+n)), local=v.getUint32(p+42,true)
   if(!path || /[\\:\x00-\x1f]/.test(path)||path.startsWith('/')||path.replace(/\/$/,'').split('/').some(s=>!s||s==='.'||s==='..'||/[. ]$/.test(s)))throw Error()
   if(v.getUint32(local,true)!==0x04034b50 || dec.decode(b.subarray(local+30,local+30+v.getUint16(local+26,true)))!==path)throw Error()
   p+=46+n+v.getUint16(p+30,true)+v.getUint16(p+32,true)
  }
  err.value='正在收录这个角色包…'
  try{
   const r=await deskpetImport(f)
   await loadChars()
   d.value.pet=r.id
   d.value.mod=`${r.name||r.id}（已收录，共 ${r.count} 个）`
   err.value=`已收录「${r.name||r.id}」。`
  }catch(e){err.value=`收录失败：${e.message||e}`}
 }catch{err.value='未收录：ZIP 损坏、过大或含不安全的路径。'}
}
</script>
<template>
 <button v-if="book.initiated" class="link" @click="emit('back')">← 存草稿并回目录</button>
 <template v-if="page===3">
  <label>目标对象署名<input v-model="d.name" maxlength="32" placeholder="你想怎样称呼 ta？"></label><small v-if="duplicate">已有同名对象，请换一个署名。</small>
  <label>你们是什么关系<select v-model="d.relation"><option value="lover">恋人</option><option value="friend">朋友</option></select></label>
  <label>性别<select v-model="d.gender"><option value="female">女生（她）</option><option value="male">男生（他）</option></select></label>
  <fieldset class="pick-source"><legend>这份档案从哪儿来（三选一）</legend>
   <label class="inline"><input v-model="source" type="radio" value="prompt"> 我写的人物小传</label>
   <label class="inline"><input v-model="source" type="radio" value="file"> 聊天记录文件</label>
   <label class="inline"><input v-model="source" type="radio" value="wechat"> 从微信采集</label>
  </fieldset>
  <fieldset :disabled="running.length>0" @input="reset">
   <label v-if="source==='prompt'">提示词 / 人物小传
     <textarea v-model="d.prompt" :class="{'drag-over':promptDrag}"
       placeholder="记下 ta 的语气、习惯，或一句难忘的话。也可以把 .txt 文件直接拖进来。"
       @dragover.prevent="promptDrag=true" @dragenter.prevent="promptDrag=true"
       @dragleave.prevent="promptDrag=false" @drop.prevent="dropPrompt"/>
     <small class="note">把写好的 .txt 拖进上面的框，文本会自动填进来；已有内容会被替换。</small>
   </label>
   <label v-else-if="source==='file'">聊天记录（txt，一行一句）<input type="file" accept=".txt,text/plain" @change="pickFile">{{d.file}}</label>
   <details v-else><summary>从微信采集</summary>
    <p class="note">在本机操作微信：搜索昵称、截图、向上翻页。采完先校对，再蒸馏；不确认就不会进档案。</p>
    <p class="note warn">开始前请先把微信主窗口打开、摆在桌面前台（最小化或被挡住都行，不能只留在托盘里）。</p>
    <button class="secondary" :disabled="!d.name.trim()||running.length>0" @click="openCapture">打开采集向导</button>
    <small v-if="!d.name.trim()">先填上面的「目标对象署名」。</small>
    <small v-else-if="d.personaId">已建档 #{{d.personaId}}，采集会挂在这个名字下。</small>
   </details>
  </fieldset>
  <button v-if="source!=='wechat'" class="secondary" :disabled="!valid||subBusy" @click="submitDistill">{{subBusy?'正在跑…':'提交蒸馏'}}</button>
  <p v-if="subMsg" class="note">{{subMsg}}</p>
  <div v-for="(n,i) in names" class="progress" :class="barClass(i)">
    <span>{{n}}</span><progress :value="Math.max(0,d.scores[i])" max="100"/>
    <small v-if="barHint(i)">{{barHint(i)}}</small><small v-else>{{d.scores[i]}}%</small>
  </div>
  <p v-if="noCorpus" class="note small">人物小传模式下，事实与原话样例由小传本身充当，不单独抽成条目；这两栏留空是正常的。</p>
  <details>
    <summary>音色克隆 · 只属于「{{d.name||'这位人物'}}」</summary>
    <template v-if="d.scores[3]>=100">
      <p class="note bound">已绑定「{{d.name||'ta'}}」的声音。人物声音一经确定就不再改动——换人请另建一位。</p>
    </template>
    <template v-else>
    <p class="note">上传 ta 的干净人声（10 秒以上）。系统自动挑最好的一段当参考，不让你自己数第几段。</p>
    <label>参考录音<input type="file" accept="audio/*,video/*" @change="pickCloneFile"></label>
    <div class="actions">
      <button class="secondary" :disabled="cloneBusy||!cloneFile" @click="startClone">{{cloneBusy?'分析中…':'上传并分析'}}</button>
      <small v-if="!d.personaId">还没建档也没关系，会按上面的「目标对象署名」自动建一个。</small>
    </div>
    <p v-if="cloneMsg" class="note">{{cloneMsg}}</p>
    <template v-if="cloneJobData && cloneJobData.status==='done'">
      <label>试听文本（随便写，用这段文字验声音）<textarea v-model="cloneText" rows="2"/></label>
      <div class="actions">
        <button class="secondary" @click="previewClone">用这段文字试听</button>
        <button class="primary" @click="saveClone">存为「{{d.name||'ta'}}」的音色</button>
      </div>
      <audio v-if="previewUrl" :src="previewUrl" controls style="width:100%;margin:.4rem 0"></audio>
    </template>
    </template>
  </details>
  <button v-if="valid" class="primary" @click="emit('next')">继续　→</button>
 </template>
 <template v-else>
  <p>可前往 livliv.ai 制作角色包，放入 C、D 或 E 盘根目录的「livliv」文件夹，再点更新。</p>
  <button class="secondary" @click="scanChars">更新角色目录</button><button class="secondary" @click="trackOpen=true">镜头与追踪</button>
  <div class="pet-picks">
    <button v-for="c in chars" :key="c.id" type="button" class="pet-pick" :class="{ on: d.pet===c.id }" @click="d.pet=c.id">
      <img v-if="c.cover !== false" :src="charCover(c.id)" :alt="c.name" loading="lazy"
           @error="$event.target.style.display='none'">
      <span class="pet-pick-t">{{ c.name || c.id }}</span>
    </button>
    <button type="button" class="pet-pick" :class="{ on: d.pet==='我的图' }" @click="d.pet='我的图'">
      <span class="pet-pick-t">我的图</span>
    </button>
  </div>
  <label v-if="d.pet==='我的图'">选择图片<input type="file" accept="image/png,image/jpeg,image/webp" @change="picture($event.target.files[0])"><img v-if="d.picture" class="portrait" :src="d.picture"></label>
  <p role="status" class="note">{{err}}</p><button class="primary" :disabled="!valid||!d.pet||(d.pet==='我的图'&&!d.picture)" @click="emit('finish')">继续 · 编入藏书　→</button>
 </template>
 <TrackingDialog v-if="trackOpen" :person="person||null" :draft="person?null:d" @close="trackOpen=false" @notice="emit('notice', $event)"/>
 <CaptureWizard v-if="capOpen" :persona-id="d.personaId||''" :name="d.name" :relation="d.relation" :gender="d.gender" @close="capOpen=false" @created="id=>d.personaId=id" @done="onCaptureDone" @notice="emit('notice', $event)"/>
</template>
