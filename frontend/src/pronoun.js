// 性别代词：界面文案按人物的 gender 取「他 / 她」，未标注时用「ta」避免瞎猜。
// 只处理用户可见文案；模型提示词在后端根据 gender 单独装配。
export function pronoun(person, fallback = 'ta') {
  const g = String(person?.gender || '').toLowerCase()
  if (g === 'male') return '他'
  if (g === 'female') return '她'
  return fallback
}

// 所有格：他的 / 她的 / ta 的
export function pronounPoss(person) {
  return `${pronoun(person)}的`
}

// 人名兜底：有名字显示名字，没名字显示「ta」，不用写死的「她」
export function who(person) {
  return String(person?.name || '').trim() || 'ta'
}
