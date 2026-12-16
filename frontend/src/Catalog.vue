<script setup>
const props = defineProps({ people: { type: Array, default: () => [] }, activeId: { type: String, default: '' } })
const emit = defineEmits(['pick', 'create'])
const REL = { lover: '恋人', friend: '朋友', family: '家人', partner: '伴侣', rival: '对手' }
const SEX = { female: '女生', male: '男生', other: '其他', '': '' }
const relOf = (p) => REL[p.relation] || p.relation || '未标注关系'
const sexOf = (p) => SEX[p.gender] ?? ''
</script>
<template>
  <p class="note">书里住着谁，这里就列谁。点一个名字，翻到他的信页。</p>
  <div v-if="!people.length" class="empty">
    <p>书架上还空着。</p>
    <button class="primary" @click="emit('create')">收一个书虫　→</button>
  </div>
  <ul v-else class="contents">
    <li v-for="p in people" :key="p.id">
      <button class="entry" :class="{ current: String(p.id) === String(activeId) }" @click="emit('pick', p)">
        <span class="seal" aria-hidden="true">{{ (p.name || '未')[0] }}</span>
        <span class="who">
          <b>{{ p.name || '未署名' }}</b>
          <small>{{ relOf(p) }}<template v-if="sexOf(p)">　·　{{ sexOf(p) }}</template></small>
          <small class="stat">{{ p.facts ?? 0 }} 条记忆 · {{ p.examples ?? 0 }} 句原话<template v-if="p.source_stats && p.source_stats.messages"> · {{ p.source_stats.messages }} 条聊天</template></small>
        </span>
        <span class="tail">{{ String(p.id) === String(activeId) ? '在信中' : '去信　→' }}</span>
      </button>
    </li>
  </ul>
  <button v-if="people.length" class="link" @click="emit('create')">再交一个朋友</button>
</template>
<style scoped>
.contents { list-style: none; margin: .9rem 0; padding: 0; display: flex; flex-direction: column; gap: .55rem; }
.entry { width: 100%; display: grid; grid-template-columns: 2.1rem minmax(0, 1fr) auto; align-items: center; gap: .7rem;
  padding: .6rem .7rem; text-align: left; background: #f8f1de; border: 1px solid #d7cab0; border-radius: .5rem; cursor: pointer; }
.entry:hover { background: #f3ead2; }
.entry.current { border-color: #5d7e70; box-shadow: inset 3px 0 0 #5d7e70; }
.seal { display: grid; place-items: center; width: 2.1rem; height: 2.1rem; border: 1px solid #ad925d; border-radius: .3rem;
  font: 1rem var(--serif); color: #7a5c33; background: #fdf8ea; }
.who { display: flex; flex-direction: column; min-width: 0; }
.who b { font: 1rem var(--serif); color: #33291a; }
.who small { font: .74rem var(--serif); color: #7a6a4e; margin-top: .15rem; }
.who .stat { color: #9a8a6c; font-size: .7rem; }
.tail { font: .76rem var(--serif); color: #5d7e70; white-space: nowrap; }
.empty { margin: 1rem 0; }
</style>
