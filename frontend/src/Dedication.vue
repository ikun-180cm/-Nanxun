<script setup>
defineEmits(['enter'])
</script>

<template>
  <div class="dedication">
    <svg class="borderwork" aria-hidden="true" width="100%" height="100%">
      <defs>
        <g id="book-corner" fill="none" stroke="currentColor">
          <path d="M0 57V0h76 M6 36V6h48 M0 18C19 18 18 0 18 0"/>
          <path d="m10 10 3 1-2 2z" fill="currentColor"/>
        </g>
      </defs>
      <svg x="4%" y="7%" width="92%" height="86%" overflow="visible">
        <use href="#book-corner"/><g transform="scale(-1 1)"><use href="#book-corner" x="-100%"/></g>
        <g transform="scale(1 -1)"><use href="#book-corner" y="-100%"/></g>
        <g transform="scale(-1 -1)"><use href="#book-corner" x="-100%" y="-100%"/></g>
      </svg>
    </svg>
    <div class="inscription">
      <div class="polestar" aria-hidden="true"><i/><svg viewBox="0 0 32 40"><path d="m16 1 2 15 12 4-12 2-2 17-3-17-11-2 11-4z" fill="currentColor"/></svg><i/></div>
      <button type="button" class="phrase" @click="$emit('enter')">
        <span class="opening">Enjoy</span>{{ ' ' }}<span class="ending"><em>your</em> trip</span>
      </button>
      <svg class="pressmark" viewBox="0 0 220 110" fill="none" aria-hidden="true">
        <g stroke="#ac8b59" stroke-width="1"><path d="M49 77a61 61 0 1 1 122 0M54 77a56 56 0 0 1 112 0" stroke-dasharray="160 4 3 4"/>
          <path d="M83 37a7 7 0 0 0 9-9 7 7 0 1 1-9 9Z" fill="#af915d"/>
          <path d="m143 38 1 4 4 1-4 1-1 4-1-4-4-1 4-1z"/>
          <path d="M10 79h44m112 0h44M2 79h4m208 0h4"/></g>
        <g stroke="#46665d" stroke-linejoin="round">
          <path d="M43 76q18-6 30-17 5 5 10 5l11-8 16 13m13 3 15-12 8 4 9-9q13 14 23 17" opacity=".56"/>
          <path d="m102 72 10-27-1 28Z" fill="#738a79"/><path d="M114 39v36m2-29q4 13 13 23l-13 3z" fill="#dfd5af"/>
          <path d="M96 76q15 3 37-3l-7 7-22 1z" fill="#36564f"/>
          <path d="M46 83q11-3 24-1t23 0m40-1q12-3 24-1t15 0M63 88q13-3 32-1m8-2q10 2 22-1m9 2 20-1M80 93l20-1m6 2 17-1m-27 6 15-1" opacity=".66"/>
        </g>
      </svg>
    </div>
  </div>
</template>

<style scoped>
.dedication{position:absolute;inset:0;overflow:hidden;isolation:isolate;container-type:size;border-radius:inherit;
  background:radial-gradient(ellipse at 50% 50%,transparent 45%,#ad926413),repeating-linear-gradient(7deg,transparent 0 3px,#9c805407 3px 4px)}
.borderwork{position:absolute;inset:0;color:#aa915f;opacity:.69;pointer-events:none}
.inscription{position:absolute;inset:0;display:grid;place-items:center;grid-template:1fr / 1fr}
.inscription>*{grid-area:1 / 1}
.phrase{position:relative;z-index:1;display:grid;align-items:baseline;grid-template-columns:1fr 1fr;column-gap:.29em;width:max-content;max-width:92%;padding:.16em .04em .23em;border:0;background:none;
  font:italic 400 clamp(1.7rem,min(8.4cqw,17cqh),12rem)/1.1 "Palatino Linotype","Book Antiqua",Georgia,serif;color:#294b43;letter-spacing:-.06em;white-space:nowrap;
  transition:color .35s;animation:imprint .85s ease-out both}
.opening{text-align:right}.ending{text-align:left}.ending em{font-size:.53em;letter-spacing:-.04em;font-weight:400;margin-right:.09em}
.phrase:hover,.phrase:focus-visible{background:none;color:#785b37}.phrase:focus-visible{outline:1px dashed #947748;outline-offset:.12em}
.phrase::after{content:"";position:absolute;left:28%;right:28%;bottom:.05em;height:1px;background:linear-gradient(90deg,transparent,#a58753,transparent);transform:scaleX(.15);opacity:0;transition:.35s}
.phrase:hover::after,.phrase:focus-visible::after{transform:scaleX(1);opacity:1}
.polestar{position:absolute;top:23%;display:flex;align-items:center;gap:.8rem;color:#a38551}
.polestar svg{width:clamp(.8rem,1.55cqw,2rem);height:auto}.polestar i{width:clamp(1.4rem,4.1cqw,6rem);height:1px;background:linear-gradient(90deg,transparent,#b9a279)}.polestar i:last-child{transform:scaleX(-1)}
.pressmark{position:absolute;top:65%;width:min(18cqw,36cqh);height:auto;opacity:.9;pointer-events:none}
@keyframes imprint{from{opacity:0;translate:0 .08em}to{opacity:1;translate:0 0}}
@media(prefers-reduced-motion:reduce){.phrase,.phrase::after{animation:none;transition:none}}
</style>
