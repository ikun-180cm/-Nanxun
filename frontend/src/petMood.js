/**
 * 「这一轮她该摆什么动作」的判定。
 *
 * 用户定的规则（2026-11-13）：
 *   只在①语音电话里她说话 ②点播放她的语音条 时张嘴（动作为「说话」），其余时候闭嘴；
 *   平常 → 自然；好笑 → 笑；被惹怒 → 生气；
 *   肯定 → 点头；否定/拒绝 → 摇头；私密害羞 → 害羞；
 *   我提议做点什么、她答应了 → 跳一下 + 笑。
 *
 * 这里只做文本层面的粗判（不花钱、不阻塞），判不出来的就回「自然」——
 * 宁可不动，也不要瞎演。
 */

const PROPOSE =
  /(要不要|想不想|一起去|去不去|来不来|约不约|陪我|一起(去|吃|看|玩|逛|听|做)|周末.{0,6}(吗|呢|？|\?)|今晚.{0,6}(吗|呢|？|\?)|(好|行|可以)(不|吗|么))/i

const AGREE =
  /(好啊|好呀|好嘛|好嘞|好的|行啊|行呀|可以啊|可以呀|可以嘛|要得|走嘛|走吧|去嘛|去吧|来吧|当然|没问题|安排|定了|等我|冲|来啊|来呀|来嘛)/

const DENY =
  /(不行|不要|不去|不想去|不想|算了|改天|下次吧|没空|不可以|拒绝|不了|别了|不约|再说吧)/

const AFFIRM =
  /(^|[，。！？、\s])(对|对的|是的|是啊|没错|确实|就是|嗯嗯|好啊|可以|行|好)/

const SHY =
  /(害羞|脸红|羞|不好意思|讨厌啦|别说了|别说这个|私密|秘密|小秘密|不敢说|难为情)/

const FUNNY = /(哈哈|hhh|笑死|好笑|乐死|噗|太逗|绷不住)/i

const ANGRY = /(生气|气死|烦死|讨厌|别这样|滚|闭嘴|不爽|哼)/

function hit(re, s) {
  return !!(re && s && re.test(s))
}

/**
 * @param {{userText?:string, replyText?:string, moodLabel?:string}} ctx
 * @returns {{kind: 'smile'|'angry'|null, act: 'nod'|'shake'|'shy'|'hop'|null, why: string}}
 */
export function decideEmote(ctx) {
  const user = String((ctx && ctx.userText) || '')
  const reply = String((ctx && ctx.replyText) || '')
  const mood = String((ctx && ctx.moodLabel) || '')

  if (hit(PROPOSE, user) && hit(AGREE, reply)) {
    return { kind: 'smile', act: 'hop', why: 'proposal-agreed' }
  }
  if (hit(DENY, reply)) return { kind: null, act: 'shake', why: 'deny' }
  if (hit(SHY, reply) || hit(SHY, user)) return { kind: null, act: 'shy', why: 'shy' }
  if (hit(FUNNY, reply) || hit(FUNNY, user)) return { kind: 'smile', act: null, why: 'funny' }
  if (hit(ANGRY, reply) || /angry|生气|愤怒/i.test(mood)) {
    return { kind: 'angry', act: null, why: 'angry' }
  }
  if (hit(AFFIRM, reply)) return { kind: null, act: 'nod', why: 'affirm' }
  return { kind: null, act: null, why: 'neutral' }
}

export default { decideEmote }
