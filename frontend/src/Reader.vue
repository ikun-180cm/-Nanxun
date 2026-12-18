<script setup>
import { ref, watch, nextTick, onMounted } from 'vue'
import { shelf } from './library'
import { login, register, resetPassword, isLoggedIn, me } from './api'
const emit=defineEmits(['enter','locked','terms'])
const mode=ref('登录'), name=ref(shelf.last), pass=ref(''), question=ref(''), answer=ref(''), code=ref(''), typed=ref(''), canvas=ref(), consent=ref(false), message=ref(''), busy=ref(false), oldPass=ref(''), gender=ref('female')
function captcha(){
  code.value=Array.from(crypto.getRandomValues(new Uint8Array(4)),n=>'23456789ABCDEFGHJKLMNPQRSTUVWXYZ'[n%32]).join('')
  typed.value=''
  const c=canvas.value?.getContext('2d'); if(!c)return
  c.fillStyle='#e5dfc9'; c.fillRect(0,0,144,48)
  for(let i=0;i<9;i++){c.strokeStyle='#b6b09c';c.beginPath();c.moveTo(Math.random()*144,0);c.lineTo(Math.random()*144,48);c.stroke()}
  Array.from(code.value).forEach((v,i)=>{c.save();c.translate(13+31*i,33);c.rotate((Math.random()-.5)*.4);c.font='italic bold 26px Georgia';c.fillStyle='#284946';c.fillText(v,0,0);c.restore()})
}
onMounted(async () => {
  captcha()
  // 已经登过就直接进书，不用每次重新签名
  if (isLoggedIn()) {
    try { const u = await me(); emit('enter', { name: u.nickname || u.username }) } catch { /* token 过期就去掉，让用户重登 */ }
  }
})
watch(mode,async()=>{message.value='';pass.value='';answer.value='';oldPass.value='';await nextTick();captcha()})
async function submit(){
  if(busy.value || shelf.lockedUntil>Date.now())return
  busy.value=true
  try {
    const id=name.value.trim()
    const valid=typed.value.trim().toUpperCase()===code.value
    if(!valid){message.value='图形验证码不符，请再试一次。';captcha();return}
    if(!id){message.value='请先签下你的名字。';return}
    if(pass.value.length<8){message.value='请使用至少八位的密码。';return}

    if(mode.value==='注册'){
      if(!consent.value){message.value='请先阅读同意书。';return}
      if(!question.value.trim() || !answer.value.trim()){message.value='请设置安全问答，忘记密码时要用。';return}
      await register(id, pass.value, id, question.value.trim(), answer.value.trim(), gender.value)
      const u = await me()
      shelf.last=id; shelf.failures=0
      emit('enter', { name: u.nickname || u.username })
      return
    }
    if(mode.value==='重置密码'){
      if(!question.value.trim() && !oldPass.value){
        message.value='请填安全问答；旧账号没设问答的，填原密码。';return
      }
      const r = await resetPassword({
        username: id, question: question.value.trim(), answer: answer.value.trim(),
        old_password: oldPass.value, new_password: pass.value,
      })
      shelf.failures=0
      message.value = r.note || '密码已重置，请用新密码登录。'
      mode.value='登录'; await nextTick(); captcha()
      return
    }

    await login(id, pass.value)
    const u = await me()
    shelf.failures=0; shelf.last=id
    emit('enter', { name: u.nickname || u.username })
  }catch(err){
    shelf.failures++
    if(shelf.failures>=10){shelf.failures=0;shelf.lockedUntil=Date.now()+180000;emit('locked')}
    else message.value=`${err && err.message ? err.message : '登录失败'}，还有 ${10-shelf.failures} 次机会。`
    captcha()
  }finally{busy.value=false}
}
</script>
<template>
  <div class="tabs"><button v-for="t in ['登录','注册','重置密码']" :class="{chosen:t===mode}" @click="mode=t">{{t}}</button></div>
  <form @submit.prevent="submit">
    <label>读者署名<input v-model="name" required maxlength="32" placeholder="在扉页签下你的名字" autocomplete="username"></label>
    <label>{{mode==='重置密码'?'新密码':'密码'}}<input v-model="pass" required type="password" :autocomplete="mode==='登录'?'current-password':'new-password'" placeholder="至少八位"></label>
    <div v-if="mode==='注册'" class="gender-field">
      <span class="gender-label">你的性别</span>
      <div class="gender-pick" role="radiogroup" aria-label="你的性别">
        <label class="gender-card" :class="{picked:gender==='female'}">
          <input type="radio" v-model="gender" value="female">
          <span class="glyph">她</span>
          <span class="hint">女生</span>
        </label>
        <label class="gender-card" :class="{picked:gender==='male'}">
          <input type="radio" v-model="gender" value="male">
          <span class="glyph">他</span>
          <span class="hint">男生</span>
        </label>
      </div>
      <small class="note">用于 ta 回忆你时的称呼</small>
    </div>
    <label v-if="mode==='注册'||mode==='重置密码'">安全提问<input v-model="question" maxlength="64" placeholder="例如：你第一只猫叫什么"></label>
    <label v-if="mode==='注册'||mode==='重置密码'">安全回答<input v-model="answer" :type="mode==='注册'?'text':'password'" maxlength="64" placeholder="重置密码时要填的答案"></label>
    <label v-if="mode==='重置密码'">原密码（旧账号没设问答时填）<input v-model="oldPass" type="password" autocomplete="current-password" placeholder="设过问答可留空"></label>
    <label>图形验证码<span class="captcha"><input v-model="typed" required maxlength="4" placeholder="输入右侧字符"><button type="button" title="更换验证码" @click="captcha"><canvas ref="canvas" width="144" height="48"/></button></span></label>
    <label class="inline" v-if="mode==='注册'"><input type="checkbox" v-model="consent" required> 我已阅读 <button type="button" class="link" @click="emit('terms')">AI 标识与同意书</button></label>
    <p class="note" role="status">{{message}}</p><button class="primary" :disabled="busy">{{mode==='登录'?'登录并翻页':mode}}　→</button>
  </form>
</template>

<style scoped>
.gender-field{display:block;margin:.65rem 0}
.gender-label{display:block;color:#5c6155;font-size:.85rem;margin-bottom:.45rem}
.gender-pick{display:flex;gap:.7rem}
.gender-card{
  position:relative;display:flex;flex-direction:column;align-items:center;justify-content:center;
  min-width:5.2rem;padding:.5rem .8rem;margin:0;cursor:pointer;
  border:1px solid #c6bda7;border-radius:10px;
  background:#fffaf088;color:#5c6155;
  transition:border-color .18s,background .18s,box-shadow .18s,transform .18s;
}
.gender-card:hover{border-color:#8fa293;background:#fffdf6;transform:translateY(-1px)}
.gender-card.picked{
  border-color:#294743;background:#eef3ea;
  box-shadow:0 0 0 2px #29474322 inset;color:#294743;
}
.gender-card input{position:absolute;opacity:0;width:1px;height:1px;margin:0}
.gender-card .glyph{font:500 1.45rem var(--serif,Georgia,serif);line-height:1.25}
.gender-card .hint{font-size:.72rem;color:var(--dim,#8a8070);letter-spacing:.05em}
.gender-card.picked .hint{color:#4a6a60}
</style>
