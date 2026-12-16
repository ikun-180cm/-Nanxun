// ?slow / ?pause 调试开关只在开发环境生效
const DEV = import.meta.env.DEV

// Only the outgoing sheet is printed. All revealed text belongs to the live Vue page.
const make = (className, parent) => {
  const el = document.createElement('div')
  el.className = className
  parent?.append(el)
  return el
}

export function printPage(el) {
  const rect = el.getBoundingClientRect()
  const copy = el.cloneNode(true)
  const original = el.querySelectorAll('*'), printed = copy.querySelectorAll('*')
  const scroll = []
  original.forEach((node, i) => {
    const other = printed[i]
    if (node instanceof HTMLCanvasElement) {
      other.getContext('2d').drawImage(node,0,0)
    } else if (node instanceof HTMLInputElement && node.type !== 'file') {
      other.value = node.type === 'password' ? '•'.repeat(Math.min(12,node.value.length)) : node.value
      other.checked = node.checked
    } else if (node instanceof HTMLTextAreaElement) other.textContent = node.value
    else if (node instanceof HTMLSelectElement) Array.from(other.options).forEach((o,j)=>o.defaultSelected=node.options[j].selected)
    if(node.scrollTop || node.scrollLeft){
      other.dataset.printScroll=String(scroll.length)
      scroll.push([node.scrollLeft,node.scrollTop])
    }
  })
  copy.querySelectorAll('audio,video').forEach(m=>{m.removeAttribute('src');m.preload='none'})
  copy.inert = true
  return {rect,copy,scroll,cover:el.querySelector('.hardback')?.getBoundingClientRect()}
}

export function turnPaper(host, from, to, backward, complete, gesture) {
  const dest=to.getBoundingClientRect()
  const area = host.getBoundingClientRect()
  const x = Math.min(from.rect.left,dest.left), y = Math.min(from.rect.top,dest.top)
  const w = Math.max(from.rect.right,dest.right)-x, h = Math.max(from.rect.bottom,dest.bottom)-y
  Object.assign(host.style,{left:`${x-area.left}px`,top:`${y-area.top}px`,width:`${w}px`,height:`${h}px`})
  const mask=make('outgoing-paper',host),curl=make('paper-curl',host)
  const sheet=from.copy
  Object.assign(sheet.style,{position:'absolute',margin:'0',left:`${from.rect.left-x}px`,top:`${from.rect.top-y}px`,width:`${from.rect.width}px`,height:`${from.rect.height}px`,maxWidth:'none'})
  mask.append(sheet)
  sheet.querySelectorAll('[data-print-scroll]').forEach(node=>node.scrollTo(...from.scroll[Number(node.dataset.printScroll)]))
  const ns='http://www.w3.org/2000/svg'
  const svg=document.createElementNS(ns,'svg')
  svg.setAttribute('viewBox','0 0 1000 1000');svg.setAttribute('preserveAspectRatio','none')
  svg.innerHTML='<defs><linearGradient id="curl-wash"><stop stop-color="#8e7a5740"/><stop offset=".18" stop-color="#dacbad"/><stop offset=".49" stop-color="#fff9e9"/><stop offset=".76" stop-color="#e2d5bb"/><stop offset="1" stop-color="#8b7959"/></linearGradient></defs><path d="M80 0 Q-90 500 80 1000 L800 1000 Q1100 490 560 0 Z" fill="url(#curl-wash)"/>'
  curl.append(svg)
  const masks=[], folds=[],creases=[],grips=[],rests=[],thumbs=[],shadows=[]
  let contact
  if(gesture){
    Object.assign(gesture.style,{left:host.style.left,top:host.style.top,width:host.style.width,height:host.style.height})
    contact=make('finger-shadow',gesture)
  }
  const clamp=n=>Math.max(0,Math.min(1,n)),smooth=n=>n*n*(3-2*n)
  const dir=backward?1:-1
  for(let i=0;i<=80;i++){
    const t=i/80, reach=gesture?smooth(clamp(t/.15)):1,release=gesture?smooth(clamp((t-.85)/.15)):0
    const p=gesture?smooth(clamp((t-.15)/.70)):smooth(t), lift=Math.sin(Math.PI*p)
    const edge=backward?p:1-p
    const top=edge-dir*.013*lift,mid=edge+dir*.023*lift,bot=edge+dir*.017*lift
    const point=(u,v)=>`${(u*100).toFixed(4)}% ${v}%`
    const anchor=backward?1:0
    // Lift the lower tip ahead of the rest of the leaf, under the reader's pinch.
    const gripY=.70-.08*lift,corner=from.cover
    // 手要贴着「正在掀的那条边」出现：往前翻从右缘起手、往右翻回从左缘起手。
    // corner 是硬封壳的右边界，合上时它落在书脊（≈0.5w），直接拿来当起点会让手从书中央冒出来。
    const rawStart=corner?(corner.right-x)/w:backward?.012:.988
    const startX=backward?Math.min(rawStart,.14):Math.max(rawStart,.86)
    const startY=Math.min(corner?(corner.bottom-y)/h-.04:.80,.86)
    const gripX=startX*(1-p)+(backward?.988:.012)*p+dir*.045*lift
    const gy=gripY+(startY-.88)*(1-p)
    const tip=gripX+(backward?-.012:.012)*(1-lift)
    const cornerEdge=corner?edge+(tip-edge)*smooth(clamp(t/.15)):tip
    masks.push({clipPath:`polygon(${point(anchor,0)},${point(top,0)},${point(mid,50)},${point(cornerEdge,gy*100)},${point(bot,100)},${point(anchor,100)})`})
    // A narrow curled margin travels on the same timeline as the exposed ink.
    folds.push({opacity:Math.min(1,lift*6)})
    const ribbon=(offset)=>[ [top,0],[mid,.5],[cornerEdge,gy],[bot,1] ].map(([u,v])=>`${(u+offset)*1000} ${v*1000}`)
    const face=ribbon(0),back=ribbon(-dir*.029*lift).reverse()
    creases.push({d:`path("M ${face.join(' L ')} L ${back.join(' L ')} Z")`})
    if(gesture){
      const dx=-dir*24*(1-reach)+dir*12*release,dy=32*(1-reach)+38*release
      const opacity=clamp(reach*3)*(1-release)
      grips.push({transform:`translate(${gripX*w+dx}px,${gy*h+dy}px) rotate(${dir*(7*(1-reach)-12*lift+6*release)}deg)`,opacity})
      const restX=corner?(corner.left-x+corner.width*.08)/w:backward?.93:.07
      rests.push({transform:`translate(${restX*w}px,${(corner?startY+.02:.93)*h+dy*.7}px) rotate(${-dir*(5+3*lift)}deg)`,opacity:opacity*(1-.65*smooth(clamp((p-.63)/.26)))})
      thumbs.push({transform:`rotate(${(10*(1-reach)+9*release)}deg)`})
      shadows.push({transform:`translate(${gripX*w}px,${gy*h+3+lift*3}px) scale(${.72+.28*reach-.2*lift})`,opacity:opacity*(.46-.18*lift)})
    }
  }
  // ?slow=5 会把整段翻页放慢五倍，方便逐帧看手和纸的咬合；正式链接不带这个参数。
  const slow = DEV ? (Number(new URLSearchParams(location.search).get('slow')) || 1) : 1
  // 翻页播放速率：0.7 倍速（速度 ×0.7 → 时长 ÷0.7 ≈ ×1.43）。
  // reveal/fold/creases 与手势共用同一 timing，保证手与纸始终咬合一致。
  const rate = 0.7
  const timing={duration:(gesture?1060:660)*slow/rate,easing:'linear',fill:'both'}
  const reveal=mask.animate(masks,timing), fold=curl.animate(folds,timing)
  const motions=[reveal,fold,svg.querySelector('path').animate(creases,timing)]
  if(gesture){
    // 现在的手是整张立绘（只有 .turning 一层）：逐个查，缺哪个就跳过哪个，
    // 免得一个新组件少挂一个节点就把整段翻页动画打断。
    const turnEl=gesture.querySelector('.turning')
    const restEl=gesture.querySelector('.steady')
    const thumbEl=gesture.querySelector('.turning .pinching-thumb')
    if(turnEl)motions.push(turnEl.animate(grips,timing))
    if(restEl)motions.push(restEl.animate(rests,timing))
    if(thumbEl)motions.push(thumbEl.animate(thumbs,timing))
    if(contact)motions.push(contact.animate(shadows,timing))
  }
  for(const a of motions)a.startTime=document.timeline.currentTime
  // ?pause=0.45 把动画定格在某个进度上（配合 ?slow=），只为截图检查手的咬合；正式链接不带。
  const freeze = DEV ? Number(new URLSearchParams(location.search).get('pause')) : 0
  if(freeze>0&&freeze<1)setTimeout(()=>{for(const a of motions){a.pause();a.currentTime=timing.duration*freeze}},40)
  // ?early=1 让“翻完”先回调、动画继续跑，便于截图逐帧检查；正式链接不带。
  let landed=false
  const finish=()=>{if(landed)return;landed=true;complete()}
  if(DEV&&new URLSearchParams(location.search).get('early')==='1')setTimeout(finish,300)
  reveal.onfinish=finish
  return ()=>{motions.forEach(a=>a.cancel());contact?.remove();host.replaceChildren()}
}
