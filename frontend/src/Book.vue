<script setup>
import {ref,computed,watch,onMounted,onBeforeUnmount,nextTick} from 'vue'
import {printPage,turnPaper} from './paperTurn'
import {playCoverEntrance,playCoverExit} from './coverEntrance'
import NightSky from './NightSky.vue'
import Hands from './Hands.vue'
import Bookworm from './Bookworm.vue'
import Reader from './Reader.vue'
import Instruments from './Instruments.vue'
import Workshop from './Workshop.vue'
import Correspondence from './Correspondence.vue'
import Catalog from './Catalog.vue'
import Dedication from './Dedication.vue'
import MemoryDrawer from './MemoryDrawer.vue'
import {shelf,draft,prune,volume,proofMode} from './library'
import {deleteAccount,listPersonas,activatePersona,createPersona,deskpetStatus,deskpetConfig,listConversations,openConversation,loadMessages,listTrash,patchPersona,restorePersona,purgePersona,deletePersona, clearToken, personaDetail } from './api'
const chapters=['卷首','扉页留名','调校声息','拾取故人','为影着衣','往来目录','尺素相谈','暂存残页']
const en=['FRONT COVER','EX LIBRIS','INSTRUMENTS','PORTRAIT STUDY','THE AVATAR','CONTENTS','CORRESPONDENCE','THE ARCHIVE']
const epigraph=['','一本书，从一个名字开始。','让声音找到回来的路。','把记得的细节，慢慢写下。','给相逢挑一个模样。','那些名字，各自成章。','见字如面。','告别也可以有余地。']
const page=ref(0),book=ref(null),id=ref(''),motion=ref(false),reverse=ref(false),withHands=ref(false),creating=ref(false),dialog=ref(''),desc=ref(''),confirmAction=ref(null),toast=ref(''),now=ref(Date.now()),online=ref(navigator.onLine),auto=ref(false)
const desktop=window.desktop,serial=n=>String(n).padStart(2,'0')
// 袖色每次登录随机换一种（月白/绯红/藕荷/雾青四选一），本次使用左右手共用同一色，
// 下次登录重随。与书本身的 sleeve 无关，纯视觉轮换。
const sleeveTone=ref(Math.floor(Math.random()*4))
let tick,stopTurn,toastTimer,advanceTimer,startX,startY,pending,disposed=false
const stage=ref(null),paper=ref(null),gesture=ref(null),restLeftEl=ref(null),restRightEl=ref(null)
// 翻页侧静置手用同步 DOM 隐藏：Vue 的 v-if/class 更新要等下一帧（约 0.1~0.2s），
// 这段延迟里静置手会和刚淡入的翻页手叠成两只手。直接改 style 是同步的，零残留。
function hideRestSide(hideLeft){
 const l=restLeftEl.value,r=restRightEl.value
 if(l)l.style.visibility=hideLeft?'hidden':''
 if(r)r.style.visibility=hideLeft?'':'hidden'
}
function restoreRestHands(){
 const l=restLeftEl.value,r=restRightEl.value
 if(l)l.style.visibility=''
 if(r)r.style.visibility=''
}
// 封面入场：书拉到中心 → 连续翻页 → 揭出登录页。与 flip() 并列，只接管封面这一个入口。
const entrance=ref(false),entVeil=ref(null),entBg=ref(null),entUnder=ref(null),entBook=ref(null),entCover=ref(null),entBack=ref(null),entFlip=ref(null),entHold=ref(null)
let cancelEntrance=null
const calling=ref(false)
const petKey=ref(0)
const personas=ref([])
const trash=ref([])
const active=computed(()=>personas.value.find(p=>String(p.id)===String(id.value))
  || book.value?.people.find(p=>p.id===id.value))
const remain=computed(()=>Math.max(0,Math.ceil((shelf.lockedUntil-now.value)/1000)))
const trip=computed(()=>page.value===5&&book.value&&!book.value.initiated&&book.value.people.length)
if(proofMode){
 book.value=volume('试阅');book.value.reached=5
 book.value.people.push({id:'proof',name:'江遥',picture:'',messages:[],notes:{'记忆':[],'说话方式':[],'知识库':[]}})
 id.value='proof';page.value=5
 if(new URLSearchParams(location.search).get('proof')==='chat'){
  page.value=6;book.value.initiated=true;book.value.reached=7
  book.value.people[0].messages.push({who:'我',body:'今天想在这里坐一会儿。'},{who:'样稿 · AI',body:'那就不赶路了。把书摊开，慢慢说。'})
 }
}
function notice(s){toast.value=s;clearTimeout(toastTimer);toastTimer=setTimeout(()=>toast.value='',4500)}
function modal(title,body,action=null){dialog.value=title;desc.value=body;confirmAction.value=action}
function terms(){modal('AI 标识与使用同意书',[
 '<b>一、这是什么</b>',
 '南熏集是一个情感陪伴工具。书中的「书虫」由人工智能生成，不是真人，也不具备意识、情感或法律主体资格。ta 的说话方式来自你导入的聊天记录与文字材料，声音来自你上传的录音；所有生成内容均为 AI 输出，请以 AI 视之，勿当作真实个人的意思表示。',
 '',
 '<b>二、素材的授权</b>',
 '你只能导入自己有权使用的对话、照片与录音。若素材中出现第三方（对方本人、群聊成员、未成年人），须先取得其同意；不得导入他人隐私信息、工作秘密或未经授权的内容。',
 '',
 '<b>三、数据存在哪</b>',
 '账号、记忆、音色、会话等数据保存在本机（后端数据库与 uploads 目录），不会主动上传到我方服务器。但以下情形会向第三方发送内容，请知悉：',
 '· 对话时会把文本发给你配置的大模型服务商（如 DeepSeek）；',
 '· 语音合成时会把文本发给相应的 TTS 服务商，克隆音色时还会上传你提供的参考录音；',
 '· 语音识别在你启用本地引擎时于本机处理。',
 '这些服务由各自供应商提供，受其隐私政策约束。卸载前请用「导出数据 / 备份」自行留存，本系统不提供云端同步，删除数据后无法找回。',
 '',
 '<b>四、你能做什么</b>',
 '可随时删除单条记忆、撕掉会话、清空回收站、注销账号。注销会连同人格、会话、记忆、音色一并删除，不可恢复；已导出的备份文件需你自行销毁。回收站中的人格保留三天后可恢复，超期将被永久清除。',
 '',
 '<b>五、不能做什么</b>',
 '不得用本系统生成虚假身份、伪造证据、冒充他人或伪造他人言论；不得用于诈骗、骚扰、侵犯名誉或隐私；不得绕过 AI 标识把生成内容当作真人发言对外发布；不得导入或传播违法违规内容。',
 '',
 '<b>六、关于插件（MOD）</b>',
 '插件是可在进程内运行的本地扩展，能读取对话上下文并改写输出。它们是第三方代码，不经过沙箱隔离；请只安装来源可信、你已审阅过代码的插件。启用插件后，对话内容可能被插件处理，后果由使用者自行承担。',
 '',
 '<b>七、风险与边界</b>',
 '本系统用于个人情感陪伴与回忆整理，不提供心理治疗、医疗或法律建议。若你正处于心理危机，请及时联系专业机构或求助热线。AI 可能出错或产生误导性内容，重要决定请勿依赖生成结果。',
 '',
 '<b>八、开源与免责</b>',
 '本项目以开源方式发布，按「现状」提供，不作任何明示或暗示的担保。使用者应自行评估数据合规性与适用法律风险；因使用、修改或分发本项目产生的任何后果，由使用者自行承担。',
].join('<br>'))}
function land(){
 if(!pending)return
 const {after}=pending;pending=null;stopTurn?.();stopTurn=null;motion.value=false
 restoreRestHands()  // 同步恢复两只静置手
 after?.()
}
const warm=ref(null)
const memOpen=ref(false)
// 进信页前先把「会话 + 历史 + 桌宠状态」拿到手：翻页动画期间只做渲染，不再等网络。
async function warmUp(p){
 const key=String(p.id)
 if(warm.value&&warm.value.key===key)return warm.value
 const pet=await deskpetStatus(key).catch(()=>null)
 let conv=null,msgs=[]
 try{const cs=await listConversations(key);conv=cs[0]||await openConversation(key)}catch{}
 if(conv){try{msgs=await loadMessages(conv.id,60)}catch{}}
 warm.value={key,pet,conv,msgs}
 return warm.value
}
function openCover(){
 if(remain.value||motion.value||entrance.value)return
 // 无障碍降级：减少动效偏好直接走原来的单次翻页，不播放入场序列。
 if(matchMedia('(prefers-reduced-motion: reduce)').matches){flip(1);return}
 // 封面 section 马上会被 v-if 卸载，先量尺寸、连 canvas 一起克隆书壳。
 const bookEl=stage.value?.querySelector('.hardback')
 const fromRect=bookEl?.getBoundingClientRect()
 const coverCopy=bookEl?printPage(bookEl).copy:null
 // 幕后就位登录页：入场层盖在上面，最后一翻揭开的就是它，尺寸天然一致。
 motion.value=true;entrance.value=true
 reverse.value=false;withHands.value=true;pending={after:undefined};page.value=1;calling.value=false
 nextTick(()=>{
  const spreadEl=stage.value
  // 硬壳背面＝第一章简介：把登录页左页 .leaf.intro 克隆一份（含 canvas 星空）。
  const introEl=spreadEl?.querySelector('.leaf.intro')
  const introCopy=introEl?printPage(introEl).copy:null
  // 登录页揭示层：整页克隆，随硬壳翻起从左向右显现。
  const spreadCopy=spreadEl?printPage(spreadEl).copy:null
  cancelEntrance=playCoverEntrance({
   veil:entVeil.value,coverCopy,fromRect,introCopy,
   targetRect:spreadEl?.getBoundingClientRect(),
   dom:{bg:entBg.value,bookHost:entBook.value,coverSlot:entCover.value,
        backSlot:entBack.value,under:entUnder.value,spreadCopy,
        flipHand:entFlip.value,holdHand:entHold.value,
        restLeft:spreadEl?.querySelector('.rest-side.left .palm-anchor'),
        restRight:spreadEl?.querySelector('.rest-side.right .palm-anchor')},
   onFinish:()=>{entrance.value=false;motion.value=false;restoreRestHands();cancelEntrance=null},
  })
 })
}
// 从第一章登录页返回封面：播放入场动画的倒放（合书）。其余页返回仍走 flip(0) 的常规翻页。
function closeCover(){
 if(remain.value||motion.value||entrance.value)return
 if(matchMedia('(prefers-reduced-motion: reduce)').matches){flip(0,true);return}
 // 当前 page=1：登录页还在，先量它、克隆左页简介与整页，并记下入场归位用的静置手屏幕坐标。
 const spreadEl=stage.value
 const screen=el=>{if(!el)return null;const r=el.getBoundingClientRect();return {x:r.left,y:r.top}}
 const flipPos=screen(spreadEl?.querySelector('.rest-side.left .palm-anchor'))
 const holdPos=screen(spreadEl?.querySelector('.rest-side.right .palm-anchor'))
 const introEl=spreadEl?.querySelector('.leaf.intro')
 const introCopy=introEl?printPage(introEl).copy:null
 const spreadCopy=spreadEl?printPage(spreadEl).copy:null
 const targetRect=spreadEl?.getBoundingClientRect()
 // 幕后就位封面页：倒放结束时书正好飞回它的原位，veil 卸载后无缝露出。
 motion.value=true;entrance.value=true
 reverse.value=false;withHands.value=true;pending={after:undefined};page.value=0;calling.value=false
 book.value=null;id.value='';auto.value=false;clearTimeout(advanceTimer)
 nextTick(()=>{
  const coverEl=stage.value?.querySelector('.hardback')
  const fromRect=coverEl?.getBoundingClientRect()
  const coverCopy=coverEl?printPage(coverEl).copy:null
  // veil 此刻已挂载：把静置手屏幕坐标换算成 veil 局部坐标，与入场归位终点一致。
  const vr=entVeil.value?.getBoundingClientRect()
  const toLocal=p=>p&&vr?{x:p.x-vr.left,y:p.y-vr.top}:null
  cancelEntrance=playCoverExit({
   veil:entVeil.value,coverCopy,introCopy,spreadCopy,fromRect,targetRect,
   handAnchor:{flip:toLocal(flipPos),hold:toLocal(holdPos)},
   dom:{bg:entBg.value,bookHost:entBook.value,coverSlot:entCover.value,
        backSlot:entBack.value,under:entUnder.value,flipHand:entFlip.value,holdHand:entHold.value},
   onFinish:()=>{entrance.value=false;motion.value=false;restoreRestHands();cancelEntrance=null},
  })
 })
}
async function flip(n,force=false,prepare,after){ if(n===page.value||n<0||n>7||motion.value||(!force&&auto.value))return
 // 第一章登录页返回封面 → 走入场倒放；其余页返回保持原常规翻页。
 if(n===0&&page.value===1&&!matchMedia('(prefers-reduced-motion: reduce)').matches){closeCover();return}
 if(n>0&&remain.value)return
 if(n>1&&!book.value || n>1&&n>(book.value?.reached||1))return
 if(n===6&&!active.value)return
 if(n===7)await loadTrash()
 if(n===7&&book.value)prune(book.value)
 if(n===6&&active.value)await warmUp(active.value)
 reverse.value=n<page.value
 withHands.value=!auto.value
  if(!motion.value)withHands.value=true
 const animate=!matchMedia('(prefers-reduced-motion: reduce)').matches
 const previous=animate?printPage(stage.value):null
 // 同步隐藏翻页侧静置手（reverse → 隐藏左手，否则隐藏右手），与翻页手出现同帧
 if(withHands.value&&!entrance.value)hideRestSide(reverse.value)
 pending={after};motion.value=true;page.value=n;calling.value=false
 if(n===0){book.value=null;id.value='';auto.value=false;clearTimeout(advanceTimer)}
 prepare?.()
 if(!animate){land();return}
 await nextTick()
 if(disposed)return
 try {stopTurn=turnPaper(paper.value,previous,stage.value,reverse.value,land,gesture.value)}
 catch(error){console.warn('纸面动画不可用',error);if(import.meta.env.DEV)notice('翻页动画失败：'+(error&&error.message?error.message:error));land()}
}
async function loadPersonas(){
  try{personas.value=await listPersonas()}catch(err){notice(`${err.message||'目录读取失败'}，先看看样稿。`);personas.value=[]}
}
/* 聊天页改完手记后：名义上刷新书虫，实际也要把目录里的人重新拉一遍，否则顶部关系还是旧的。 */
async function onProfileSaved(){
  petKey.value++
  await loadPersonas()
}
async function login(a){
 sleeveTone.value=Math.floor(Math.random()*4)  // 每次登录重一种袖色，双手一致
 book.value={name:a.name,settings:{},draft:draft(),people:[],bin:[],reached:7,initiated:true,firstId:''}
 await loadPersonas();id.value=personas.value[0]?String(personas.value[0].id):''
 if(!personas.value.length)notice('书架上还空着，先去「拾取故人」收一个书虫。')
 flip(5,true,()=>{auto.value=false})
}
function next(n){book.value.reached=Math.max(book.value.reached,n);flip(n,true)}
/* 第 4 页可能是「给已有的人换模样」：进页时把 ta 的档案填进草稿，否则保存会把名字读空。 */
watch([page,active],()=>{
 if(page.value!==4||!active.value)return
 const p=active.value,d=book.value?.draft
 if(!d)return
 if(!d.name)d.name=p.name||''
 if(!d.relation)d.relation=p.relation||'friend'
 if(!d.gender)d.gender=p.gender||''
 /* 只有草稿还没指向别人时，才把当前人物当成编辑对象；
    否则从第三章新建人物时会被误当成「给正在聊的那位换形象」。 */
 if(!d.personaId && (!d.name || d.name===p.name)) d.personaId=p.id
},{flush:'post'})

async function finish(){
 const b=book.value,d=b.draft,n=d.name.trim()
 if(!n)return notice('先给 ta 起个名字。')
 /* 第 4 页是「给已有人换模样」，只更新形象与偏好，绝不改名；
    第 3 页只有在名字仍是同一个人时才是编辑，改了名就是另一个人。 */
 const onPortrait=page.value===4&&!!active.value&&String(d.personaId||'')===String(active.value.id)
 const same=b.people.find(p=>String(p.id)===String(d.personaId||''))
 /* 第 3/4 页的草稿可能已经由 ensurePersona 建过档：id 对得上名字就沿用，
    对不上（用户改了名）就当作新人物，绝不拿旧 id 去改写别人。 */
 let editing=''
 if(onPortrait) editing=String(active.value.id)
 else if(d.personaId){
  try{ const det=await personaDetail(d.personaId); if((det.name||'')===n) editing=String(det.id) }catch{}
 }
 if(!editing && same && same.name===n) editing=String(same.id)
 if(b.people.some(p=>p.name===n&&String(p.id)!==editing))return notice('已有同名对象，请换一个署名。')
 if(creating.value)return
 creating.value=true
 try{
  let made
  if(editing){
    if(onPortrait){
      await patchPersona(editing,{relation:d.relation||'friend',gender:d.gender||'',custom_prompt:d.prompt.trim()})
    }else{
      await patchPersona(editing,{name:n,relation:d.relation||'friend',gender:d.gender||'',custom_prompt:d.prompt.trim()})
    }
    made={id:editing,name:onPortrait?(active.value.name||n):n}
  }else{
    made=await createPersona({name:n,relation:d.relation||'friend',gender:d.gender||'',mode:d.prompt.trim()?'prompt':'blank',custom_prompt:d.prompt.trim()})
  }
  await loadPersonas()
  const fresh=personas.value.find(p=>String(p.id)===String(made.id))||made
  b.reached=Math.max(b.reached,7)
  id.value=String(fresh.id)
  await activatePersona(fresh.id).catch(()=>{})
  if(d.pet==='我的图'&&d.picture)await deskpetConfig({persona_id:fresh.id,source:'image',image:d.picture}).catch(()=>{})
 else if(d.pet)await deskpetConfig({persona_id:fresh.id,source:'livliv',character:d.pet,camera:!!d.camera}).catch(()=>{})
  b.initiated=true
  b.draft=draft()
  await warmUp(fresh)
  flip(6,true)
  notice(`「${n}」已编入藏书。`)
 }catch(err){
  notice(`建立人格失败：${err.message||err}`)
 }finally{creating.value=false}
}
function enter(p){if(motion.value)return;id.value=String(p.id);book.value.reached=Math.max(6,book.value.reached)
 flip(6,true,()=>{book.value.initiated=true;book.value.reached=7
  if(!proofMode)activatePersona(p.id).catch(err=>notice(`切换失败：${err.message||err}`))})}
async function discard(){const p=active.value;if(!p)return;modal('移入回收站？','三天内可从第七页恢复。',async()=>{
 try{await deletePersona(p.id);await loadPersonas();await loadTrash();id.value=personas.value[0]?String(personas.value[0].id):'';flip(5,true);notice(`「${p.name}」已移入残页。`)}
 catch(err){notice(`移入残页失败：${err.message||err}`)}})}
async function restore(p){
 try{await restorePersona(p.id);await loadTrash();await loadPersonas();id.value=String(p.id);notice(`「${p.name}」已回到目录。`)}
 catch(err){notice(`复原失败：${err.message||err}`)}
}
function purge(p){modal('永久删除？','这份对象记录将无法恢复。',async()=>{
 try{
  await purgePersona(p.id)
  await loadTrash()
  await loadPersonas()
  if(String(id.value)===String(p.id)){ id.value=personas.value[0]?String(personas.value[0].id):'' }
  notice(`「${p.name}」已彻底删除。`)
 }catch(err){notice(`删除失败：${err.message||err}`)}})}
async function loadTrash(){
 try{trash.value=await listTrash()}catch{trash.value=[]}
}
function logout(){clearToken();book.value=null;id.value='';flip(0,true)}
function removeAccount(){const b=book.value;modal('注销账号？','这个账号名下的人格、会话与记忆都会从本机一起清掉，且无法恢复。',async()=>{
 try{
  const r=await deleteAccount()
  clearToken()
  shelf.accounts=shelf.accounts.filter(a=>a.name!==b.name)
  if(shelf.last===b.name)shelf.last=''
  book.value=null; id.value=''
  notice('账号已注销。')
  flip(0,true)
 }catch(err){notice(`注销失败：${err.message||err}`)}
})}
function jump(n){if(n===6&&trip.value)return;flip(n)}
function swipe(e){const t=e.changedTouches[0];if(Math.abs(t.clientX-startX)>90&&Math.abs(t.clientY-startY)<50)jump(page.value+(t.clientX<startX?1:-1))}
function key(e){if(dialog.value){if(e.key==='Escape')dialog.value='';return}
 if(e.key==='Escape'){flip(0,true);return}
 if(e.target.closest('input,textarea,select,button,summary,[contenteditable]'))return
 if(['ArrowLeft','ArrowRight'].includes(e.key)){e.preventDefault();jump(page.value+(e.key==='ArrowLeft'?-1:1))}
}
function network(){online.value=navigator.onLine}
// 追踪开关变了：把预热缓存丢掉并重建桌宠 iframe，否则旧的 ?cam=1 会一直跑着
function deskpetChanged(){warm.value=null;petKey.value++}
onMounted(()=>{
 withHands.value=!auto.value
tick=setInterval(()=>{now.value=Date.now();if(page.value===7&&book.value)prune(book.value)},1000);window.addEventListener('keydown',key);window.addEventListener('online',network);window.addEventListener('offline',network);window.addEventListener('nanxun:deskpet',deskpetChanged)
 if(shelf.accounts.some(a=>a.initiated))notice('启动自检：本地书库可读，推理与播放器未接入。')
 // ?autoplay=1 仅供开发时观察翻页动画（配合 ?slow= 逐帧看手），正式链接不带。
 // ?back=1 搭配 autoplay 用：先跳到第 7 页，再往右翻回第 6 页，专门看反向的手。
 if(import.meta.env.DEV&&new URLSearchParams(location.search).get('autoplay')==='1'){const q=new URLSearchParams(location.search)
  if(import.meta.env.DEV&&q.get('back')==='1'){page.value=7;setTimeout(()=>flip(6,true),700)}else setTimeout(()=>flip(page.value+1,true),700)}})
onBeforeUnmount(()=>{disposed=true;cancelEntrance?.();stopTurn?.();clearInterval(tick);[advanceTimer,toastTimer].forEach(clearTimeout);window.removeEventListener('keydown',key);window.removeEventListener('online',network);window.removeEventListener('offline',network);window.removeEventListener('nanxun:deskpet',deskpetChanged)})
</script>
<template>
 <div class="desk">
  <header class="mast"><div class="brand"><i>熏</i><b>南熏书房</b><span> / </span><small>NANXUN LIBRARY</small></div>
   <div class="tools"><span class="status">本机藏本</span><button @click="terms">阅读须知</button><template v-if="desktop"><button aria-label="最小化" @click="desktop.minimize()">−</button><button aria-label="最大化" @click="desktop.maximize()">□</button><button aria-label="关闭" @click="desktop.close()">×</button></template></div>
  </header>
  <main @touchstart="startX=$event.touches[0].clientX;startY=$event.touches[0].clientY" @touchend="swipe">
  <div class="running"><span>PRIVATE COLLECTION　/　私人藏书</span><span>VOL. Ⅰ　 ·　 陪伴手记</span></div>
  <section ref="stage" v-if="page===0" class="coverstage" :class="{'cover-entrancing':entrance}" :inert="motion">
   <div class="display" @click="openCover"><div class="bookshadow"></div><button class="hardback" :disabled="!!remain" @click.stop="openCover" aria-label="翻开南熏集"><div class="gild"><small>THE NANXUN COLLECTION</small><div class="paint"><NightSky/></div><b>南 熏 集</b><span>一 部 私 人 陪 伴 手 记</span><i>VOLUME　Ⅰ</i></div><strong v-if="remain" class="lock">暂时合卷<br>{{serial(Math.floor(remain/60))}}:{{serial(remain%60)}}</strong></button><div class="platen">FIG. 01　 /　 星夜江湾</div></div>
   <div class="blurb"><div class="kicker"><i></i> THE COMPANION EDITION</div><h1>南熏集<span>藏<br>本</span></h1><div class="italic">The Nanxun Collection</div><div class="rule"></div><p class="poem">把相遇写成书，<br>让每一次想念都有回页。</p><p class="muted">一本关于声音、记忆与陪伴的私人藏书。</p>
    <button class="primary open" :disabled="!!remain" @click="openCover">翻开此书 <span>⟶</span></button><div class="catalogue">馆藏编号　 NX · 001　 /　 全七章</div></div>
  </section>
  <section ref="stage" v-else class="spread" :class="{blank:trip}" :inert="motion">
   <Dedication v-if="trip" @enter="enter(book.people[0])"/>
   <template v-else><Bookworm v-if="page===6&&active" :key="petKey" :person="active" :settings="book.settings" :calling="calling" :prefetched="warm&&warm.key===String(active.id)?warm.pet:null"/><div v-else class="leaf intro"><small class="kicker">NANXUN　/　{{en[page]}}</small><div class="frontis"><span>第 {{'〇一二三四五六七'[page]}} 章</span><h1>{{chapters[page]}}</h1><p>{{epigraph[page]}}</p><div class="vignette"><NightSky/></div></div><small class="folio">南 熏 集　 ·　 私 藏 本</small></div>
    <div class="leaf writing" :key="page"><small class="kicker">FOLIO　{{serial(page)}}　 /　 {{en[page]}}</small><h2 v-if="page!==5">{{['','读者书签','环境与偏好','编写人物小传','挑选书虫形象','我的往来',calling?'千里传音':'往来信笺','回收站'][page]}}</h2>
     <template v-if="page===1"><template v-if="book"><p>{{book.name}}，你已登录。</p><button @click="logout">退出登录</button> <button @click="removeAccount">注销账号</button></template><Reader v-else @enter="login" @locked="now=Date.now();flip(0,true)" @terms="terms"/></template>
     <Instruments v-if="page===2" :book="book" :persona-id="active?.id || personas.find(p=>p.is_active)?.id || ''" @next="next(3)" @terms="terms"/>
     <Workshop v-if="page===3||page===4" :book="book" :page="page" :person="active" @next="next(4)" @finish="finish" @back="flip(5)" @notice="notice"/>
      <Catalog v-if="page===5&&book" :people="personas" :active-id="id" @pick="enter" @create="flip(3)"/>
      <template v-if="page===5&&!book"><p class="empty">先在扉页签上你的名字。</p></template>
     <Correspondence v-if="page===6&&active" :warm="warm" :person="active" :book="book" @pet-refresh="onProfileSaved" @calling="calling=$event" @notice="notice" @discard="discard"/>
     <template v-if="page===7"><p class="small">残页留存三天，过期后自动清理。</p><p class="empty" v-if="!trash.length">这里没有等待归还的残页。</p><article v-for="p in trash" :key="p.id"><b>{{p.name}}</b><p>剩余 {{Math.max(0, Math.ceil((3 - ((Date.now() - Date.parse(p.deleted_at))/86400000)))) }} 天</p><button @click="restore(p)">恢复</button> <button @click="purge(p)">彻底删除</button></article></template>
    </div></template>
   <!-- 平时两只手搭在书的两侧；要翻哪边，哪边的手抬起来（抬起的那侧交给下方 gesture 层） -->
   <div v-if="withHands&&!trip" class="rest-hands" aria-hidden="true">
    <!-- 入场序列期间（entrance）两只真实静置手都不 gone：它们被入场幕盖住看不见，
         但保持 opacity:1，等入场手归位到位、幕卸载的瞬间即可无缝接管，
         避免右手从 gone 淡入的 .45s 断档造成「闪烁消失再出现」。 -->
    <!-- 翻页侧静置手在 motion 期间直接从 DOM 移除（而非 opacity 淡出）：
         gesture 手的 opacity 关键帧从 0 淡入需要约 0.2s，若静置手靠过渡淡出会与它重叠出「两只手」。
         v-if 卸载是瞬时的，物理上杜绝残留；归位时重新挂载，靠入场淡入保持柔顺。 -->
    <div ref="restLeftEl" class="rest-side left"><Hands :tone="sleeveTone" side="left" rest/></div>
    <div ref="restRightEl" class="rest-side right"><Hands :tone="sleeveTone" side="right" rest/></div>
   </div>
   <template v-if="!trip"><button class="edge prev" aria-label="上一页" @click="jump(page-1)">‹</button><button class="edge after" aria-label="下一页" :disabled="page>=7||page>=(book?.reached||1)||(page===5&&!active)" @click="jump(page+1)">›</button></template>
   <nav v-if="book?.initiated" class="ribbons" aria-label="章节书签"><button v-for="n in [2,5,7]" @click="jump(n)">{{chapters[n].slice(-2)}}</button><button class="mem" :disabled="!active" @click="memOpen=true">记忆</button></nav>
  </section>
  <div v-if="motion" ref="paper" class="paper-flight" aria-hidden="true" inert></div>
  <!-- 入场序列自带 entFlip/entHold 两只手；期间不能挂载常规翻页手势手，否则收尾幕淡出时会与它们叠成多余的手 -->
  <div v-if="motion&&withHands&&!entrance" ref="gesture" class="reader-gesture" aria-hidden="true" inert><Hands :tone="sleeveTone" :side="reverse?'left':'right'"/></div>
  <!-- 封面入场专用层：合上的书移到中缝 → 双手掀开硬壳 → 揭出登录页。只在这段序列存在。 -->
  <div v-if="entrance" ref="entVeil" class="entrance-veil" aria-hidden="true" inert>
   <div ref="entBg" class="entrance-bg"></div>
   <div ref="entUnder" class="entrance-under"></div>
   <div ref="entBook" class="entrance-book">
    <div class="hardcover-rigid">
     <!-- 书口厚度层：沿右缘立起的纸叠侧面，让硬壳有实体厚度而非零厚度平面 -->
     <i class="cover-edge" aria-hidden="true"></i>
     <div ref="entCover" class="entrance-cover"></div>
     <div ref="entBack" class="entrance-back"></div>
    </div>
   </div>
   <div ref="entHold" class="entrance-hand reader-gesture"><Hands :tone="sleeveTone" side="right" rest/></div>
   <div ref="entFlip" class="entrance-hand reader-gesture"><Hands :tone="sleeveTone" side="left"/></div>
  </div>
  </main>
  <footer><span><i class="dot"></i> {{online?'本地阅读模式':'已断网 · 这一页暂时用不了云端服务'}}</span><span class="keys">←　→　翻页　　 Esc　合书</span><b>{{page?'第 '+serial(page)+' 页':'封面'}}　 /　 07</b></footer>
  <MemoryDrawer v-if="memOpen&&active" :person="active" @close="memOpen=false" @notice="notice"/><div v-if="toast" class="toast" role="status">{{toast}}</div>
  <div class="veil" v-if="dialog"><section role="dialog" aria-modal="true" :aria-label="dialog"><p class="kicker">READER'S NOTE</p><h2>{{dialog}}</h2><p class="terms" v-html="desc"></p><button class="secondary" @click="dialog=''">{{confirmAction?'取消':'知道了'}}</button> <button v-if="confirmAction" class="primary" @click="confirmAction();dialog=''">确认</button></section></div>
 </div>
</template>
