<script>
let printedSky
</script>
<script setup>
import { ref,onMounted } from 'vue'
const surface=ref()
onMounted(()=>{
  const g=surface.value.getContext('2d'), w=800,h=900
  if(printedSky){g.drawImage(printedSky,0,0);return}
  let seed=531
  const rnd=()=>((seed=(Math.imul(seed,1664525)+1013904223)>>>0)/4294967296)
  const pick=a=>a[Math.floor(rnd()*a.length)]
  function mark(x,y,len,a,color,width,bend=.1){
    g.strokeStyle=color;g.lineWidth=width;g.beginPath();g.moveTo(x,y)
    g.quadraticCurveTo(x+Math.cos(a+bend)*len*.56,y+Math.sin(a+bend)*len*.56,x+Math.cos(a)*len,y+Math.sin(a)*len);g.stroke()
  }
  g.fillStyle='#183953';g.fillRect(0,0,w,h);g.lineCap='round'
  const stars=[[595,163,65],[185,160,26],[337,77,17],[96,291,16],[449,238,19],[725,355,14],[326,395,11],[518,356,9]]
  for(let i=0;i<52000;i++){
    const x=rnd()*w,y=rnd()*670
    let a=.32*Math.cos(x/89+y/80)-.33, colors=['#164465','#2a5874','#3b778a','#31647c','#193f65','#82978b','#254b68']
    let radial=Infinity, star
    for(const s of stars){const d=Math.hypot(x-s[0],(y-s[1])*1.14)/s[2];if(d<radial){radial=d;star=s}}
    if(radial<3.7){a=Math.atan2(y-star[1],x-star[0])+Math.PI/2+.11
      if(radial<.64)colors=['#ffe8a2','#e4b65b','#f8d885']
      else if(radial<1.4 || (radial<2.35 && Math.sin(radial*15)>.6))colors=['#a7aa84','#9b9c73','#c5b784','#ebcd82','#74918e']
    }else {const dx=x-300,dy=(y-315)*1.48;if(Math.hypot(dx,dy)<230)a=Math.atan2(dy,dx)+1.23}
    g.globalAlpha=.42+rnd()*.56;mark(x,y,3+rnd()*20,a,pick(colors),.8+rnd()*4.8,.33)
  }
  g.globalAlpha=1
  function ridge(base,amp,freq,color,shades){
    const line=x=>base+Math.sin(x/freq)*amp+Math.cos(x/57)*17+Math.sin(x/23)*5
    g.fillStyle=color;g.beginPath();g.moveTo(-2,h);for(let x=-2;x<w+4;x+=3)g.lineTo(x,line(x));g.lineTo(w+3,h);g.fill()
    for(let i=0;i<9200;i++){const x=rnd()*w,y=rnd()*h;if(y>line(x))mark(x,y,rnd()*15+2,Math.atan((line(x+2)-line(x))/2)+rnd()*.4,pick(shades),1+rnd()*3)}
  }
  ridge(493,48,103,'#345f70',['#486f7a','#306079','#597d80'])
  ridge(556,63,137,'#224c58',['#315c64','#365e67','#224954'])
  ridge(641,33,93,'#173e40',['#315345','#577361','#19413e'])
  g.fillStyle='#537779';g.beginPath();g.moveTo(540,633);g.bezierCurveTo(700,669,192,668,369,733);g.bezierCurveTo(546,797,432,818,200,900);g.lineTo(720,900);g.bezierCurveTo(830,788,464,758,441,726);g.bezierCurveTo(309,683,755,661,540,633);g.fill()
  g.save();g.clip()
  for(let i=0;i<23000;i++){const x=rnd()*w,y=632+rnd()*270;mark(x,y,3+rnd()*35,-.03,pick(['#769a9a','#bec095','#8f9f8e','#ebcc90','#507878']),rnd()*3+1)}
  g.restore()
  for(let i=0;i<62;i++){const x=400+rnd()*334,y=613+rnd()*24;g.fillStyle='#253d43';g.fillRect(x,y,9,8);g.fillStyle=pick(['#efca77','#d3964e']);g.fillRect(x+2,y+3,2,3)}
  for(const [cx,top,b] of [[81,329,87],[141,485,48],[25,584,45],[750,553,40]]){
    for(let i=0;i<9400;i++){const f=rnd(),y=top+f*(h-top),x=cx+(rnd()-.5)*b*(Math.sin(f*2.6)*1.4+.02)+Math.sin(f*12)*b*.08;mark(x,y,5+rnd()*17,-1.36+rnd()*.42,pick(['#122e30','#183632','#254338','#304b3d','#253c37']),2+rnd()*4)}
  }
  printedSky=surface.value
})
</script>
<template><canvas class="night" ref="surface" width="800" height="900" role="img" aria-label="油彩笔触绘成的江南星夜，金色星光映照远山和河湾"/></template>
