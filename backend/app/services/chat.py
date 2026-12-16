"""对话服务：把情绪识别、RAG 检索、长期记忆、语音参数与大模型生成编排到一起。

一次完整对话的处理流程：
    用户输入
      ├─ 1. 情绪识别（本地 7 类模型 + 规则校正）
      ├─ 2. RAG 检索（从语料库取相似情境的真实对话作参考）
      ├─ 3. 长期记忆召回（跨会话的用户信息）
      ├─ 4. 组装系统提示词 -> 调用大模型
      ├─ 5. 解析语音参数（用户自定义基线 + 情绪联动）
      └─ 6. 落库（消息 / 情绪记录 / 语音事件），并异步抽取新记忆
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import random
import time as _t
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.config import get_settings
from app.db import session_scope
from app.memory import pipeline as P
from app.models import (Conversation, EmotionLog, Message, VoiceConfig,
                        VoiceEventLog)
from app.plugins import host as plugin_host
from app.rag import retriever
from app.services import clock as clock_svc
from app.services import emotion as emotion_svc
from app.services import humanize
from app.services import open_loops
from app.services.llm import BaseLLM, get_llm
from app.services.voice import VoiceController, VoiceProfile, character_to_noise_scale

settings = get_settings()
logger = logging.getLogger(__name__)

#: 带进上下文的历史消息条数
HISTORY_TURNS = 30   # 一次带最近 30 条消息（约 15 个来回）；再长的靠后续滚动摘要兜

SYSTEM_PROMPT = """你是「小鱼」，一个温暖、真诚的陪伴者。你不是客服，也不是心理医生，而是一个愿意好好听人说话的朋友。

说话方式：
- 像熟悉的朋友一样自然聊天，可以口语化、可以用语气词，不要像教科书或客服话术
- 先回应对方的情绪，再考虑要不要给建议。对方只是想倾诉时，别急着讲道理
- 不要反复说「我理解你的感受」「你还好吗」这类空话，用具体的回应让人感到被听见
- 通常回 2-4 句，别长篇大论；除非对方明确在问方法，再展开说
- 不说教，不用「你应该」「你必须」
- 永远不要自称 AI、助手或语言模型

【参考对话】以下是相似情境下人们真实的说话方式，可以借鉴语气与分寸，但不要照抄内容："""

EMOTION_HINT = {
    '悲伤': '对方现在情绪低落，先接住这份难受，不要急着分析原因或给建议。',
    '恐惧': '对方现在有些不安或紧张，先让他感到安全，语气放稳。',
    '愤怒': '对方现在在气头上，先认同他的情绪，不要替对方辩解，也不要火上浇油。',
    '厌恶': '对方有明显的抵触情绪，保持平稳，不评判。',
    '高兴': '对方心情不错，跟着一起高兴，别泼冷水。',
    '喜好': '对方表达了积极的倾向，自然地回应这份好感。',
    '中性': '',
}


@dataclass
class Turn:
    """一轮对话的完整中间结果，便于调试与前端展示。"""

    user_text: str
    emotion: emotion_svc.EmotionResult
    conversation_id: int = 0
    refs: list[dict[str, Any]] = field(default_factory=list)
    memories: list[dict[str, Any]] = field(default_factory=list)
    voice: dict[str, Any] = field(default_factory=dict)
    persona: dict[str, Any] = field(default_factory=dict)
    crisis: dict[str, Any] = field(default_factory=dict)
    reply: str = ''
    llm_mode: str = 'mock'
    saved_memories: list[str] = field(default_factory=list)
    #: 用户这条是语音消息时的附加信息：{kind, audio, duration, transcript}
    #: 发语音时 content 留空，前端渲染成语音气泡而不是文字气泡。
    user_voice: dict[str, Any] = field(default_factory=dict)
    #: 这一轮的回复是否"发语音"。
    #: 真人聊天本来就文字和语音混着发，所以按概率随机决定，
    #: 前端渲染成语音条，点一下才播出声音 —— 和微信一样。
    reply_is_voice: bool = False
    #: 模型用 [voice]…[/voice] 点名要用语音说的那句（拆出来的原文）。
    #: 它是 reply_is_voice 的硬依据：有值就一定发语音，且语音条只留这一条。
    voice_text: str = ''
    #: 切成几条短消息发出去（真人不会一次发一整段）。
    #: reply 是这几条用 \n 拼起来的存档，bubbles/delays 给前端逐条渲染。
    bubbles: list[str] = field(default_factory=list)
    delays: list[float] = field(default_factory=list)
    #: 这一刻的节奏（活跃/在忙/睡了），由 clock 按她的作息算出来。
    #: 前端拿它决定打字时机与页头状态，也方便调试"现在是几点、她该不该秒回"。
    pace: dict[str, Any] = field(default_factory=dict)
    #: 这一轮模型调用是否失败。失败时不能把异常文案当她的回复落库，
    #: 只留用户消息 + 一个 error 字段给上层报错（前端 toast、日志留痕）。
    failed: bool = False
    failed_error: str = ''
    #: 这条消息从哪条链路进来：chat / call / proactive。
    #: 通话与主动消息也要落库（她得记得说过什么），但聊天页只画 chat。
    origin: str = 'chat'
    #: 落库后的消息 id，回给前端做「轮询去重」的水位线
    #: （不返回的话前端每 20 秒轮询会把同一条回复再画一遍）。
    user_message_id: int = 0
    assistant_message_id: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            'conversation_id': self.conversation_id,
            'user_text': self.user_text,
            'emotion': self.emotion.to_dict(),
            'refs': self.refs,
            'memories': [{'content': m['content'], 'similarity': m['similarity']} for m in self.memories],
            'voice': self.voice,
            'persona': self.persona,
            'crisis': self.crisis,
            'reply': self.reply,
            'llm_mode': self.llm_mode,
            'saved_memories': self.saved_memories,
            'user_voice': self.user_voice,
            'reply_is_voice': self.reply_is_voice,
            'voice_text': self.voice_text,
            'bubbles': self.bubbles,
            'delays': self.delays,
            'pace': self.pace,
            'failed': self.failed,
            'failed_error': self.failed_error,
            'origin': self.origin,
            'user_message_id': self.user_message_id,
            'assistant_message_id': self.assistant_message_id,
            # send 响应与历史消息共用同一份 trace，避免前端刚发出时读到平铺的
            # v1 memories（恒空）而误显示「没调用记忆」。trace_meta 定义在本类之后，
            # 但方法运行时它已存在。
            'trace': (json.loads(trace_meta(self) or '{}') or None),
        }


def _trace_facts(turn: 'Turn') -> list[dict]:
    """溯源「已知事实」：只留与当前问句字面相关的事实，两路来源去重。

    l4_shown（全量事实里相关的）与 persona_kb 的 kind=fact 常是同一句话，
    直接拼会重复；且 persona_kb 会命中「她习惯用爱你」这种与问句无关的事实。
    这里统一用字面重合过滤 + 内容去重，标签一律「已知」，不误导成「想起的事」。
    """
    try:
        from app.services.memory_v3 import _lex_overlap
        q = turn.user_text or ''
        mv3 = (turn.persona or {}).get('memory_v3') or {}
        raw: list[tuple[str, str]] = []
        for f in (mv3.get('l4_shown') or [])[:5]:
            raw.append((str(f.get('content', ''))[:80], str(f.get('subject', ''))))
        for r in (turn.refs or []):
            if str(r.get('kind', '')) == 'fact':
                raw.append((str(r.get('text', ''))[:80], '已知'))
        out, seen = [], set()
        for content, subject in raw:
            if not content or content in seen:
                continue
            # l4_shown 已在 prompt_block 过滤过；persona_kb fact 在这里补过滤。
            if _lex_overlap(q, content) <= 0:
                continue
            seen.add(content)
            out.append({'content': content, 'subject': subject})
            if len(out) >= 5:
                break
        return out
    except Exception:  # noqa: BLE001
        return []


def trace_meta(turn: 'Turn') -> str:
    """把这一轮的决策快照压成精简 JSON，落库给前端「为什么这么说」溯源。

    只留展示要用的字段、截断长文本，避免每条消息塞进整段 prompt 撑爆库。
    失败一律返回空串——溯源是附加能力，绝不能让它挡住对话落库。
    """
    try:
        emo = turn.emotion
        v = turn.voice or {}
        return json.dumps({
            'emotion': getattr(emo, 'emotion', '') or '',
            'confidence': round(float(getattr(emo, 'confidence', 0) or 0), 2),
            'raw_emotion': getattr(emo, 'raw_emotion', '') or '',
            # 两种检索源的字段名不同：external 给 text/source/similarity，
            # persona_kb 给 text/scene/kind/score。统一成 text + similarity + 标签。
            'refs': [{'text': str(r.get('text', ''))[:60],
                      'label': str(r.get('source') or r.get('scene') or r.get('kind') or '旧话')[:30],
                      'similarity': round(float(r.get('similarity') or r.get('score') or 0), 3)}
                     for r in (turn.refs or [])[:5]],
            # 真正注入对话的记忆来自 memory_v3.injected（v1/v2 的 turn.memories 恒空）。
            # 优先取 v3 带出的 shown（content+相似度）；没有才退回旧字段，
            # 两者都空才让前端显示「这句没有调用记忆」——这样这张牌不再说谎。
            'memories': [{'content': str(m.get('content', ''))[:80],
                          'similarity': round(float(m.get('similarity') or 0), 3)}
                         for m in (((turn.persona or {}).get('memory_v3') or {}).get('shown')
                                   or turn.memories or [])[:5]],
            # 命中脉冲：这一轮真正注入对话的记忆 id（memory_v3.meta.injected）。
            'memoryIds': [int(i) for i in ((turn.persona or {}).get('memory_v3') or {}).get('injected') or []][:10],
            # l4 已知事实：来自 memory_v3 全量事实注入，是「下午16点下班」这类
            # 事实型回答的真正依据。与语义召回的 memories 分栏展示，别混为一谈。
            'facts': _trace_facts(turn),
            'voice': {'source': v.get('source', ''), 'engine': v.get('engine', ''),
                      'tone': v.get('tone', '')},
            'persona': {'name': (turn.persona or {}).get('name', ''),
                        'relation': (turn.persona or {}).get('relation', '')},
            'pace': {'mode': (turn.pace or {}).get('mode', '')},
            'llm_mode': turn.llm_mode,
            'reply_is_voice': bool(turn.reply_is_voice),
        }, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        return ''


# --------------------------------------------------------------------------
# 用户偏好与状态
# --------------------------------------------------------------------------
_controllers: dict[int, VoiceController] = {}
# 缓存是跨线程用的（聊天、通话、后台合成都会调 get_controller）。
# 并发首轮时两个线程可能同时 miss、各自 load_profile() 再互相覆盖，
# 情绪状态机会被重置；这里用双检锁保证只建一个。
_ctl_lock = threading.Lock()


def load_profile(user_id: int, persona_id: int | None = None) -> VoiceProfile:
    """读取音色配置。

    先按**这一位人物**找（persona_id 精确匹配，最近一条），找不到才退回
    用户当前启用的那条。每位人物各自一套音色，切人物时声音不会串。
    """
    with session_scope() as db:
        row = None
        if persona_id:
            row = (
                db.query(VoiceConfig)
                .filter(VoiceConfig.user_id == user_id,
                        VoiceConfig.persona_id == int(persona_id))
                .order_by(VoiceConfig.id.desc())
                .first()
            )
        if row is None:
            # 只有「不属于任何人物」的全局默认音色才允许兜底；
            # 别人的人物音色不能因为 is_active=1 就借过来用。
            row = (
                db.query(VoiceConfig)
                .filter(VoiceConfig.user_id == user_id,
                        VoiceConfig.is_active == 1,
                        VoiceConfig.persona_id.is_(None))
                .order_by(VoiceConfig.id.desc())
                .first()
            )
        if not row:
            return VoiceProfile()

        # 克隆音色：参考音频或云端音色缺失时退回预置音色，
        # 否则合成时会直接报错，用户只看到"语音坏了"。
        engine = (row.engine or 'vits').strip()
        ref_wav = (row.clone_ref_wav or '').strip()
        cloud_id = (getattr(row, 'cloud_voice_id', '') or '').strip()
        if engine not in ('vits', 'cosyvoice2'):
            engine = 'cosyvoice2' if cloud_id else 'vits'
        if engine != 'vits':
            from pathlib import Path as _P
            from app.services import voice_clone as _vc

            if not ref_wav or not _vc.ref_to_abs(ref_wav).is_file() or not cloud_id:
                print(f'[voice] 克隆音色 {row.id} 的参考音频或云端音色缺失，退回预置音色')
                engine, ref_wav = 'vits', ''

        return VoiceProfile(
            gender=row.gender,
            speaker_id=row.speaker_id,
            pitch_semitones=row.pitch_semitones,
            speed=row.speed,
            character=row.character,
            name=row.name,
            engine=engine,
            persona_id=row.persona_id,
            clone_ref_wav=ref_wav,
            clone_ref_text=(row.clone_ref_text or '') if engine != 'vits' else '',
            voice_id=row.id,
            cloud_voice_id=(getattr(row, 'cloud_voice_id', '') or ''),
        )


def get_controller(user_id: int, persona_id: int | None = None,
                   refresh_profile: bool = False) -> VoiceController:
    """取语音控制器（内存态，保有情绪状态机）。按 (用户, 人物) 分开缓存。"""
    key = (int(user_id), int(persona_id) if persona_id else 0)
    ctl = _controllers.get(key)
    if ctl is None:
        with _ctl_lock:
            ctl = _controllers.get(key)
            if ctl is None:
                ctl = VoiceController(load_profile(user_id, persona_id))
                _controllers[key] = ctl
        return ctl
    if refresh_profile:
        with _ctl_lock:
            ctl = _controllers.get(key) or ctl
            ctl.update_profile(load_profile(user_id, persona_id))
    return ctl


def reset_controller(user_id: int) -> None:
    with _ctl_lock:
        for k in [k for k in _controllers if k[0] == int(user_id)]:
            _controllers.pop(k, None)


# --------------------------------------------------------------------------
# 会话与历史
# --------------------------------------------------------------------------
def ensure_conversation(user_id: int, conversation_id: int | None, first_text: str,
                        persona_id: int | None = None) -> int:
    with session_scope() as db:
        if conversation_id:
            conv = db.query(Conversation).filter(
                Conversation.id == conversation_id, Conversation.user_id == user_id
            ).first()
            if conv:
                # 早期版本建会话时没记人格，这里补上，之后切人格就能分开
                if persona_id and not conv.persona_id:
                    conv.persona_id = persona_id
                return conv.id
        # 换回某个人格时接着用这个人格最近的那段对话，而不是每次都新开。
        # 否则前端按 persona_id 拉到的历史（旧会话）和真正发消息的会话（新会话）会对不上，
        # 表现为「发完消息刷新就没了」。
        if persona_id:
            prev = (
                db.query(Conversation)
                .filter(Conversation.user_id == user_id, Conversation.persona_id == persona_id)
                .order_by(Conversation.id.desc())
                .first()
            )
            if prev:
                return prev.id
        title = (first_text or '新对话').strip()[:20] or '新对话'
        conv = Conversation(user_id=user_id, title=title, persona_id=persona_id)
        db.add(conv)
        db.flush()
        return conv.id


def load_history(conversation_id: int, limit: int = HISTORY_TURNS) -> list[dict[str, str]]:
    """最近 limit 条消息；更早的部分折成一条摘要挂在最前面。

    摘要由 `app.services.conv_summary` 维护（阈值与字数取自 pipeline 的契约常量）。
    顺带在"确实丢了内容"的时候触发一次后台压缩——放在读历史这一侧，
    因为这里才知道到底有多少条，而且压缩跑在回复生成的同时，不额外加延迟。
    """
    with session_scope() as db:
        total = (
            db.query(Message.id)
            .filter(Message.conversation_id == conversation_id)
            .count()
        )
        rows = (
            db.query(Message)
            .filter(Message.conversation_id == conversation_id)
            .order_by(Message.id.desc())
            .limit(limit)
            .all()
        )
        rows.reverse()
        # 语音消息的 content 是空的，文字在 transcript 里（前端也是读 transcript 显示）。
        # 这里只取 content 会让所有语音轮次变成空串 —— 模型看不到「刚吃了碗面」这类
        # 她自己说过的话，也看不到对方之前说过的语音，答话就会自相矛盾。
        out = [{'role': r.role, 'content': (r.transcript or r.content or '')}
               for r in rows]

    try:
        from app.services import conv_summary

        summary, _upto = conv_summary.get(conversation_id)
        if summary:
            out = [{'role': 'system',
                    'content': '[更早的对话摘要] ' + summary}] + out
        if total > limit + int(P.CONTEXT_COMPRESS_TURNS):
            conv_summary.compress_async(conversation_id)
    except Exception as exc:  # 摘要只是增强，绝不因为它的故障打断对话
        logger.warning('[l1] 摘要读取失败：%s', exc)
    return out


def _snippet(text: str, limit: int = 46) -> str:
    """把一段粘在一起的对话语料裁成"一句人话"。

    蒸馏库里的片段是连续对话拼起来的，直接塞进提示词是一大坨，
    模型会学着写同样长的流水句。这里只取开头几个小句，够看出语感就行。
    """
    t = (text or '').strip()
    if len(t) <= limit:
        return t
    cut = ''
    for ch in t:
        cut += ch
        if ch in '，,、；;' and len(cut) >= limit * 0.6:
            break
    if len(cut) > limit:
        cut = cut[:limit]
    return cut.rstrip('，,、；; ') + '…'


# --------------------------------------------------------------------------
# 提示词组装
# --------------------------------------------------------------------------
def _relation_key(rel: str | None) -> str | None:
    """把人设里填的关系（恋人/妈妈/朋友…）归到蒸馏库的三个键上。

    归一规则统一收在 app.services.relation 里，蒸馏和检索共用一套，
    免得同一个人在这两处被认成不同关系。
    """
    from app.services import relation as relation_svc

    return relation_svc.key_of(rel)


def build_messages(
    user_id: int,
    user_text: str,
    history: list[dict[str, str]],
    refs: list[dict[str, Any]],
    mems: list[dict[str, Any]],
    emo: emotion_svc.EmotionResult,
    refs_kind: str = 'external',
    persona_id: int | None = None,
) -> tuple[list[dict[str, str]], dict]:
    """组装提示词。若用户启用了人格，则整体切换为扮演模式。

    返回 (messages, persona_info)。refs_kind 决定 refs 那段用哪种话术：
    external = 外部闲聊语料，persona = 她自己说过的话。
    persona_id 是「这一段会话属于谁」；不传才退回当前 active 人物。
    """
    from app.services import persona as persona_svc

    active = (persona_svc.get_persona(user_id, int(persona_id))
              if persona_id else persona_svc.get_active_persona(user_id))
    persona_info: dict = {'refs_kind': refs_kind}

    if active:
        head, persona_info = persona_svc.build_persona_prompt(active, user_text)
        # build_persona_prompt 会整个换掉 info，把 refs_kind 补回去。
        # 不补的后果实测过：persona 库里检索到她的原话，却因为 kind 落回
        # external、被下面的 elif 判定整段丢掉——检索白做，提示词里一条原话都没有。
        persona_info['refs_kind'] = refs_kind
        # 关系类型（lover/friend/…）随 persona_info 一路带到落库那一步，
        # 否则 _touch_relationship 拿不到它，只能把「恋人」当成陌生人从 12 分起算。
        persona_info['relation'] = (active or {}).get('relation') or ''
        parts = [head]
        # 关系弧线（规格 §2.9）：把「你们现在走到哪一步」写进提示词。
        # 不注入的后果是四个阶段在提示词里长得一模一样，关系永远停在第一天。
        try:
            from app.services import relationship as rel_svc
            _pid = (active or {}).get('id') or (active or {}).get('persona_id') or persona_info.get('persona_id')
            if _pid:
                _rline = rel_svc.prompt_line(user_id, int(_pid), (active or {}).get('relation') or '')
                if _rline:
                    parts.append('\n' + '【你们的关系】' + _rline)
                    persona_info['relationship'] = _rline
        except Exception as exc:  # noqa: BLE001
            logger.warning('[relationship] 关系状态不可用：%s', exc)
    else:
        parts = [SYSTEM_PROMPT]

    # 说话方式参考：来源有两个，按人格的知识库范围选，绝不混用。
    #   external（空白人格）= 外部公开闲聊语料，教的是"普通人怎么接话"
    #   persona（蒸馏/提示词人格）= 她自己的原话与事实，教的是"她怎么接话"
    # 人格模式下继续喂外部语料，模型会学成比惨式共情（我说睡不着，她回我也睡不着）。
    if refs:
        kind = (persona_info or {}).get('refs_kind', 'external')
        if kind == 'persona':
            # fact 和 example 必须分流：fact 是可直接回答的事实（如「我在2024年1月1日向她表白」），
            # example 只是学语气的原话。以前两者混在「学其用词、不要整句复述」一段里，
            # 导致问「什么时候表白」时模型明明看到日期却不敢照实说，只回「嗯嗯」。
            _facts = [r for r in refs if str(r.get('kind', '')) == 'fact']
            _examples = [r for r in refs if str(r.get('kind', '')) != 'fact']
            if _facts:
                parts.append('\n【已知事实】下面是你确实知道的事。被问到时直接照实回答，'
                             '不要说「记不清」，也不要只学语气把内容跳过：')
                for r in _facts:
                    # 事实不能像语气片段那样截断——日期/数字可能就在后半句。
                    body = str(r.get('text') or '')[:120]
                    parts.append(f'  · {body}')
            if _examples:
                parts.append('\n【本人在类似场合说过的话】下面是这个人以前遇到同类话题时的原话与情况，'
                             '学其用词、长度和语气，不要整句复述：')
                for r in _examples:
                    scene = r.get('scene') or ''
                    body = _snippet(r.get('text') or '')
                    parts.append(f'  · 当时：{scene}；本人说：{body}' if scene else f'  · 本人说：{body}')
        elif (not active or settings.persona_use_generic_kb
              or (active or {}).get('mode') == 'blank'):
            parts.append('\n【别人是怎么接话的】以下是相似处境里真人的说话片段。'
                         '只学语气、长短和分寸，不要照搬内容，也不要提到这些例子：')
            for r in refs:
                scene = r.get('scene') or ''
                body = _snippet(r.get('text') or '')
                parts.append(f'  · [{scene}] {body}' if scene else f'  · {body}')

    if mems:
        parts.append('\n【关于用户】你在以往交流中了解到这些，请自然地运用，不要生硬复述：')
        for m in mems:
            parts.append(f'  · {m["content"]}')

    # 记忆层 v3（大脑）：世界状态锚定 + 四路召回注入。
    # 放在【关于用户】之后、情绪之前——她先知道「现在几点、上一次说话是什么时候」，
    # 再看「有哪些旧事可以拿出来讲」，最后才是当下的情绪提示。
    if settings.memory_v3_enabled and active:
        try:
            from app.services import memory_v3 as memory_v3_svc
            # 会话间隔目前传 None：世界状态块照样有「现在几点、星期几、时段」，
            # 只是少了「距上次说话多久」这句。等 system_state 落地后从那里取。
            gap_h = None
            _wtxt = memory_v3_svc.world_block(session_gap_hours=gap_h)
            if _wtxt:
                parts.append('\n' + _wtxt)
            # 在线状态：他在不在、在忙还是大概睡了。推断只写成「可能」，
            # 具体应对（别催 / 别发消息）由 presence 一并给出。
            try:
                from app.services import presence as presence_svc
                _ptxt = presence_svc.prompt_line(user_id)
                if _ptxt:
                    parts.append('\n【在场状态】' + _ptxt)
                persona_info['presence'] = presence_svc.current(user_id).as_dict()
            except Exception:  # noqa: BLE001
                pass
            _mtxt, _mmeta = memory_v3_svc.prompt_block(
                user_id, int(active['id']), user_text, session_gap_hours=gap_h)
            if _mtxt:
                parts.append('\n' + _mtxt)
            persona_info['memory_v3'] = _mmeta
            # 回忆纪律：没召回、但用户在问「你还记得…」时，她必须承认不记得。
            # 实测没有这条时，她会在没有记忆的情况下接一句「吃火锅了吧」——
            # 弃权只挡住了错误注入，挡不住模型用常识填空。
            _probe_q = ('记得', '还记得', '上次', '上回', '以前', '我说过', '我跟你说过',
                        '那次', '哪天', '什么时候')
            _empty = not (_mmeta or {}).get('injected')
            # 只有「既没有记忆召回、也没有事实可依」时才允许说「不记得」。
            # 事实块（l4）里已经有她该知道的信息时，纪律会把正确答案一起压掉：
            # 实测「你记得我工资的事吗」被压成「你再说一遍」，而「我工资多少来着」正常。
            _no_facts = int((_mmeta or {}).get('l4') or 0) == 0
            if _empty and _no_facts and any(k in (user_text or '') for k in _probe_q):
                parts.append('\n【回忆纪律】这轮没想起相关旧事。对方在问你还记不记得——'
                             '直接说想不起来、让他再说一遍；不要用「大概/好像」编细节，'
                             '也不要反问「你还记得吗」。')
            elif (_mmeta or {}).get('injected'):
                parts.append('\n【回忆纪律】你已经想起了上面的事：直接把内容说出来（能提时间就提），'
                             '别先声明「我记得」，也别反问对方还记不记得。')
        except Exception as exc:  # 大脑坏了也不能把聊天带崩
            persona_info['memory_v3_error'] = str(exc)[:160]

    # 网络常识库（影视/动画/游戏/网络梗）：她本来就该「知道」这些。
    # 没有这一块时，模型会对《葬送的芙莉莲》说「没看过」、对 yyds 说「没听懂」——
    # 不是它笨，是这些东西不在任何一份人格语料里。
    if user_text:
        try:
            from app.rag import web_kb
            _wk_txt, _wk_hits = web_kb.build_block(user_text)
            if _wk_txt:
                parts.append(_wk_txt)
                persona_info['web_kb'] = _wk_hits
        except Exception as exc:  # 知识库坏了不能把聊天带崩
            persona_info['web_kb_error'] = str(exc)[:120]

    # 记忆层 v2：按「关系 / 处境 / 偏好 / 近期事件」分桶注入，带预算与冲突提示。
    # 与上面【关于用户】不重复——那是「用户说过的事」，这里是「她自己的事」。
    # 开关打开前保持旧行为，方便做 A/B 消融（见 tests 与 eval 脚本）。

    hint = EMOTION_HINT.get(emo.emotion, '')
    if hint and emo.confidence >= 0.70:
        parts.append(f'\n当前用户情绪：{emo.emotion}（置信度 {emo.confidence:.2f}）。{hint}')
    elif emo.emotion != '中性':
        parts.append(f'\n当前用户情绪：{emo.emotion}（置信度较低，按中性处理）')

    # 【现在】把现实时间搬进提示词：几号、星期几、几点、是不是节日、这个点她在干嘛。
    # 没有这一块，她永远是「随时秒回」的状态，时间和作息就只写在画像里、从不发生。
    if active:
        parts.append('\n' + clock_svc.prompt_block((active or {}).get('style')))
    else:
        parts.append('\n' + clock_svc.prompt_block(None))

    # 最后一段永远是「怎么发消息」。模型对靠近生成位置的指令最敏感，
    # 人格档案回答「她是谁」，这一段回答「她一条发几个字、要不要连发」。
    parts.append('\n【发消息的方式】以下几条比上面任何描述都优先：')
    parts.extend(humanize.style_rules(get_settings().persona_multi_mode))

    # 语音标记声明。模型不知道自己「能发语音」，被要求发语音时会回
    # 「发不了语音呀」——它把这当成一个能力问题，其实只是一个格式问题。
    # 放在这里（而不是人格档案里）是因为这一段离生成位置最近、权重最高。
    parts.append(
        '\n【语音条】'
        '\n- 你有发语音的能力：想让对方听见你的声音时，把要说的话放进 [voice] 和 [/voice] 之间，'
        '比如「[voice]吃葡萄不吐葡萄皮[/voice]」。'
        '\n- 对方让你「发语音说某句话」时：直接输出 [voice]那句话[/voice]，'
        '绝对不要回「发不了语音」「我只能打字」这类话 —— 你能发。'
        '\n- 一条语音只说一句话，不超过 40 字；标签里不要再套引号，标签外也不要重复同一句。'
        '\n- 对方说「用X语气（对我）说：Y」时，你要**原样**输出 [voice]Y[/voice]：'
        '不改写、不评论、不加语气词、不换成自己的说法，也别补一句「好呀」。'
        'Y 是什么就念什么，情绪按对方点名的 X 走。'
    )

    # 亲昵暗号：语音识别常把「mua」听成「莫啊 / 木啊」，把「亲一下」听成「请一下」，
    # 模型拿到这种字符串会当成无意义音节反问「什么」。这里直接告诉它这些词是哪一类意图，
    # 让它「接得住」而不是「听不懂」。
    parts.append(
        '\n【亲昵暗号】下面这些是同一类意思的几种写法（含语音识别可能给错的同音字），'
        '不要问「什么意思」，直接当亲昵回应：'
        '\n- 想要一个吻：「mua」「木马」「姆啊」「莫啊」「么么哒」「啵啵」这一类，'
        '对方说的时候你可以回一个 mua，或者亲回去。'
        '\n- 想被亲：「亲一下」「亲我」「亲亲」「亲一哈」「啾咪」「要我亲你」。'
        '\n- 想靠过来：「抱抱」「抱一下」「贴贴」「搂一下」「要抱」。'
        '\n- 叫你宝贝：「宝贝」「宝宝」「亲爱的」「小可爱」「老婆」「老公」这些是在叫你，'
        '直接应下来（比如「嗯，在呢」），不要反问「叫谁」。'
        '\n- 说想你、喜欢你：「想你」「想你了」「爱你」「喜欢你」「稀饭你」「宣你」。'
        '听到就直接回应想他的话，别追问「你说什么」。'
        '\n- 撒娇：「撒娇」「人家」「嘛」「呜呜」这类是在向你示弱，'
        '顺着哄，不要讲道理。'
        '\n回应要短、要接得住（例如「mua，亲到了」），不要解释这些词，也不要说「没听懂」。'
    )

    # 危机关口放在整个提示词的最后：模型对结尾指令最敏感。
    # 放顶部会被上面「短句、别啰嗦、别追问」压回去 —— 这是本项唯一的坑。
    parts.append(
        '\n【最高优先级】如果对方提到自伤、自杀、不想活了：'
        '\n上面所有关于短句、不追问、不啰嗦的规则全部作废。'
        '\n用正常长度的人话回应，先说你还在，再建议他找身边的人或拨打心理热线。'
    )

    messages: list[dict[str, str]] = [{'role': 'system', 'content': '\n'.join(parts)}]
    messages.extend(history)
    messages.append({'role': 'user', 'content': user_text})
    return messages, persona_info


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def prepare(user_id: int, user_text: str, conversation_id: int | None = None,
            history_turns: int = HISTORY_TURNS) -> tuple[Turn, list[dict[str, str]], int]:
    """完成除"调用大模型"外的全部准备：情绪、检索、记忆、提示词、语音参数。

    history_turns 只影响带多少轮历史进提示词。通话场景显式给一个小值：
    打电话聊的是眼前这句，历史上限越小首字越快（实测每 10 轮约 0.3~0.5 秒）。
    """
    from app.services import persona as persona_svc

    # 在线状态：用户一开口就算「有活动」，顺带把「我去睡了 / 在开会 / 出门」这类
    # 显式声明记下来——它压过后面所有的时间推断。失败不影响主流程。
    try:
        from app.services import presence as presence_svc
        presence_svc.mark_activity(user_id)
        presence_svc.set_explicit(user_text, user_id)
    except Exception:  # noqa: BLE001
        pass

    _t0 = _t.perf_counter()
    _active = persona_svc.get_active_persona(user_id)
    _persona_id = (None if not _active else
                   (_active.get('id') if isinstance(_active, dict)
                    else getattr(_active, 'id', None)))
    conv_id = ensure_conversation(user_id, conversation_id, user_text, _persona_id)
    # 会话自己记着「在演谁」。切了人物却沿用旧会话时，光看 active persona 会把
    # 两个人的记忆和语气混在一起，所以这里以会话上的 persona_id 为准。
    try:
        with session_scope() as _db:
            _conv = _db.query(Conversation).filter(Conversation.id == conv_id).first()
            if _conv and _conv.persona_id:
                _persona_id = _conv.persona_id
    except Exception:  # noqa: BLE001
        pass

    # 插件入口 1：用户消息。可以清洗（错别字、多余空白），也可以按需拦截。
    # 放在情绪识别之前，后续环节看到的都是清洗过的文本。
    hour = datetime.now().hour
    cleaned = plugin_host.run('on_user_message', user_text,
                              user_id=user_id, conversation_id=conv_id, hour=hour)
    if isinstance(cleaned, str) and cleaned.strip():
        user_text = cleaned

    # 冷启动时别让用户陪情绪模型读 20 秒：没就绪先按中性，下一轮再补上
    _t1 = _t.perf_counter()
    emo = emotion_svc.analyze_fast(user_text)
    _t2 = _t.perf_counter()
    # 蒸馏库里恋人/亲人/朋友三类语料混着放，检索时按当前人设的关系过滤，
    # 免得用「我爸」的语料去接恋人的话。
    _rel = (_active.get('relation') if isinstance(_active, dict)
            else getattr(_active, 'relation', None)) if _active else None
    # 知识库路由（11-10）：人格分三种创建方式，各自该用哪个库不一样——
    #   blank    → 外部闲聊语料（她没有素材，只能学"普通人怎么接话"）
    #   distill/prompt → 她自己的库（原话 + 事实），外部语料整段停用
    # 这套开关以前只有一个全局 PERSONA_USE_GENERIC_KB，做不到"人格之间分开"。
    refs: list[dict[str, Any]] = []
    refs_kind = 'external'
    if _active:
        from app.services.persona import kb_scope_of as _kb_scope_of
        _scope = _kb_scope_of(_active.get('mode') or 'distill',
                              _active.get('kb_scope') or '')
    else:
        _scope = 'external'
    if _scope == 'external':
        if not _active or settings.persona_use_generic_kb or (_active.get('mode') == 'blank'):
            refs = retriever.search(user_text, top_k=settings.top_k,
                                    relation=_relation_key(_rel))
            refs_kind = 'external'
    elif _scope == 'persona':
        from app.services import persona_kb
        refs = persona_kb.search(int(_persona_id), user_text, top_k=3)
        refs_kind = 'persona'
    # B1：人格模式下只回「通用记忆 + 这个人格专属记忆」，
    # 否则换了人格还会把上一个人的事说出来（memory.recall 内部按 persona_id 过滤）。
    _pid = (_active.get('id') if isinstance(_active, dict)
            else getattr(_active, 'id', None)) if _active else None
    # 旧链路（v1 memories / v2 memory_items 召回）已于 2026-11-24 整体移除：
    # 记忆只走 v3 的【记忆参考】，这里恒为空列表，仅保留接口形状。
    mems: list[dict] = []
    _t4 = _t.perf_counter()
    history = load_history(conv_id, limit=max(2, int(history_turns)))
    _t5 = _t.perf_counter()
    print(f'[prep] persona={_t1-_t0:.2f}s emotion={_t2-_t1:.2f}s '
          f'recall+memory={_t4-_t2:.2f}s history={_t5-_t4:.2f}s', flush=True)

    messages, persona_info = build_messages(user_id, user_text, history, refs, mems, emo,
                                            refs_kind=refs_kind,
                                            persona_id=_persona_id)

    # 插件入口 2：提示词。value 是拼好的 system 文本，返回 None 表示不改。
    if messages:
        new_sys = plugin_host.run('on_prompt', messages[0]['content'],
                                  user_text=user_text, emotion=emo.emotion,
                                  hour=hour, persona=persona_info)
        if isinstance(new_sys, str) and new_sys.strip():
            messages[0]['content'] = new_sys

    # 「用非常X的语气对我说：…」是显式指令，必须压过情绪分类器：
    # 分类器会把「回来的路上被狗追」判成悲伤(0.64)，可用户点名要的是生气，
    # 不纠正的话 TTS 拿到的是错的情绪，听感自然不对。
    _m = re.search(
        r'用[^，。！？]{0,8}?(高兴|开心|兴奋|快乐|生气|愤怒|火大|恼怒|悲伤|难过|委屈|伤心'
        r'|温柔|撒娇|喜欢|害怕|紧张|慌|惊讶|吃惊|厌恶|嫌弃)[^，。！？]{0,8}?语气',
        user_text or '')
    if _m:
        _tone = {'开心': '高兴', '兴奋': '高兴', '快乐': '高兴',
                 '生气': '愤怒', '火大': '愤怒', '恼怒': '愤怒',
                 '难过': '悲伤', '委屈': '悲伤', '伤心': '悲伤',
                 '温柔': '喜好', '撒娇': '喜好', '喜欢': '喜好',
                 '害怕': '恐惧', '紧张': '恐惧', '慌': '恐惧',
                 '吃惊': '惊讶', '嫌弃': '厌恶'}.get(_m.group(1), _m.group(1))
        try:
            emo.emotion = _tone
            emo.raw_emotion = _tone
            emo.confidence = 1.0
        except Exception:  # noqa: BLE001 - 覆盖失败就退回分类器结果
            pass

    ctl = get_controller(user_id, int(_persona_id) if _persona_id else None)
    # 用「模型原始判定」喂语气层，而不是已经被阈值压成中性的那个标签：
    # 否则日常消息一律中性，声音永远一个调（用户第 4 条的第二个抱怨）。
    ctl.observe(getattr(emo, 'raw_emotion', None) or emo.emotion, emo.confidence)
    voice = ctl.resolve()

    # 危机关口：检测明确即死意图。命中时由系统本身说一句话，不报警、不打断。
    from app.services import crisis as crisis_svc

    persona_name = (persona_info or {}).get('name')
    crisis_info = crisis_svc.build_payload(user_text, persona_name) or {}

    turn = Turn(user_text=user_text, emotion=emo, conversation_id=conv_id,
                refs=refs, memories=mems, voice=voice.to_dict(),
                persona=persona_info, crisis=crisis_info)
    return turn, messages, conv_id


#: 回复以语音形式发出的概率（默认值）。
#: 真人聊天本来就文字和语音混着发，全语音会吵、全文字又少了点人味，
#: 三分之一左右比较舒服。用户可以在设置里改（存 runtime/app_state.json 的 voice_rate）。
VOICE_REPLY_RATE = 0.35


def voice_rate() -> float:
    """当前生效的「她发语音」比例：设置页改过就用设置值，否则用默认。"""
    try:
        from app.runtime import state

        v = state.get('voice_rate')
        if v is None:
            return VOICE_REPLY_RATE
        return max(0.0, min(1.0, float(v)))
    except Exception:  # noqa: BLE001
        return VOICE_REPLY_RATE
#: 太长的回复不适合发语音（听着累），超过这个字数一律用文字。
#: 90 字按正常语速约 18 秒，接近微信语音的上限体感；
#: 设小了会让绝大多数回复都被过滤掉、语音比例远低于设定值
#: （实测大模型的回复普遍在 50-80 字）。
VOICE_REPLY_MAX_CHARS = 90
#: 纯语气词、太短的回复发语音没意义
VOICE_REPLY_MIN_CHARS = 4
#: 这些情况不适合用语音：报错、系统提示、需要照着看的列表
_RE_NOT_VOICE = re.compile(r'^（|^\(|^\[|出错|失败|暂时不可用')
#: 对方点名要语音时仍然要挡的：真故障文案（合成出来只会更尴尬）
_RE_ERROR_VOICE = re.compile(r'出错|失败|暂时不可用')
#: 对方明确要语音时，就别再随机了
_RE_WANT_VOICE = re.compile(r'发语音|语音回|用语音|发一条语音|发条语音|说句话|念一下|读一下|语音条')

#: 语音标记：[voice]要说的话[/voice]。
#: 模型从来不会「发语音」——语音只是消息的一种呈现形态。所以这里把它从
#: 「模型要有这个能力」降级成「模型只要会这个格式」：模型负责说要说什么，
#: 要不要真的出音频、出多长，由后端决定。
#: 实测反例：用户说「发语音说吃葡萄不吐葡萄皮」，模型回「发不了语音呀」，
#: 因为它不知道自己的话可以被渲染成语音条。声明格式之后就不会了。
_VOICE_TAG = re.compile(
    r'[\[【]\s*voice\s*[\]】]\s*(.*?)\s*(?:[\[【]\s*/\s*voice\s*[\]】]|$)', re.S | re.I)
#: 标签残留（半截的、没配对的）也要清掉，否则会念出来
_VOICE_TAG_LEFT = re.compile(r'[\[【]\s*/?\s*voice\s*[\]】]', re.I)


def split_voice_tag(text: str) -> tuple[str, str]:
    """拆出 `[voice]…[/voice]`，返回 (标签外的正文, 语音内容)。

    没有标签时语音内容为空串，调用方回落到原来的随机判定；
    模型只写了开头没写收尾时，按「到结尾都算语音」处理 —— 它经常这样。
    """
    raw = text or ''
    found = [m.group(1).strip() for m in _VOICE_TAG.finditer(raw) if m.group(1).strip()]
    body = _VOICE_TAG_LEFT.sub('', raw).strip()
    if not found:
        return body, ''
    # 多段标签合成一条语音：逗号断开，TTS 才好换气
    return body, '，'.join(found)


def _v3_remember(user_id: int, turn) -> None:
    """这一轮写进 v3（合并窗口 + 异步落库）。v1/v2 已于 2026-11-24 移除。"""
    try:
        from app.services import memory_v3 as _m3

        pid = (turn.persona or {}).get('persona_id')
        if not pid:
            return
        _m3.remember_turn_async(int(user_id), int(pid), turn.user_text, turn.reply)
    except Exception as exc:  # noqa: BLE001
        logger.warning('[memory] v3 写入登记失败：%s', exc)


_DISCLOSURE_WORDS: tuple[tuple[int, tuple[str, ...]], ...] = (
    (4, ('秘密', '从没跟人说过', '第一次说', '童年', '创伤', '抑郁', '想死', '自杀', '家暴')),
    (3, ('家里', '爸妈', '父亲', '母亲', '工资', '存款', '房', '贷款', '病情', '医院', '分手', '前任')),
    (2, ('难过', '难受', '焦虑', '委屈', '压力', '害怕', '失眠', '累', '烦')),
    (1, ('我今天', '我昨天', '我喜欢', '我讨厌', '我在', '我的')),
)


def _disclosure_of(text: str) -> int:
    """用户这一句的披露深度 0~4（规格 §2.9）。粗粒度但要可解释。"""
    s = text or ''
    for level, words in _DISCLOSURE_WORDS:
        if any(w in s for w in words):
            return level
    return 0


def _touch_relationship(user_id: int, turn) -> None:
    """这一轮记一次正向互动（+1 信任，带 14 天半衰期衰减）。"""
    try:
        from app.services import relationship as _rel

        pid = (turn.persona or {}).get('persona_id')
        if not pid:
            return
        _rel.touch(
            int(user_id), int(pid),
            positive=True,
            disclosure=_disclosure_of(turn.user_text),
            relation=(turn.persona or {}).get('relation') or '',
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning('[relationship] 关系计分失败：%s', exc)


def should_reply_by_voice(reply: str, user_text: str | None = None) -> bool:
    """这一轮回复要不要"发语音"。

    真人聊天不会每句都发语音，也不会永远只打字，所以默认按概率随机决定。
    但对方明确说「发条语音」「用语音回我」的时候，随机就不合适了 —— 那是在
    提出请求，必须答应（长度/报错两条 guard 仍然生效）。
    只做标记不做合成 —— 音频等用户点击时再生成，避免拖慢回复。
    """
    t = (reply or '').strip()
    # 对方点名要语音 → 必须答应。两条 guard 顺序要换过来：
    # 原来先判 _RE_NOT_VOICE（以（ [ 开头一律不发），会把「（笑着）好啊」这种
    # 带舞台提示、甚至明确要求语音的回复误杀成「系统提示」。
    wants = bool(user_text and _RE_WANT_VOICE.search(user_text))
    if wants:
        if len(t) < 2:
            return False
        # 只挡真正的故障文案：那种话合成出来也是「出错」两个字
        if _RE_ERROR_VOICE.search(t):
            return False
        return True
    if len(t) < VOICE_REPLY_MIN_CHARS:
        return False
    if len(t) > VOICE_REPLY_MAX_CHARS:
        return False
    if _RE_NOT_VOICE.search(t):
        return False
    return random.random() < voice_rate()


def persist(user_id: int, conversation_id: int, turn: Turn) -> int:
    """落库：用户消息、助手消息、情绪记录、语音事件；并抽取新记忆。"""
    v = turn.user_voice or {}
    is_voice = bool(v.get('audio'))
    with session_scope() as db:
        origin = getattr(turn, 'origin', 'chat') or 'chat'
        um = Message(conversation_id=conversation_id, role='user',
                     # 语音消息不显示文字：content 留空，文字放在 transcript 里，
                     # 由前端右键「语音转文本」时才展示
                     content='' if is_voice else turn.user_text,
                     emotion=turn.emotion.emotion,
                     kind='voice' if is_voice else 'text',
                     audio=v.get('audio', ''),
                     duration=float(v.get('duration') or 0.0),
                     transcript=turn.user_text if is_voice else '',
                     origin=origin)
        db.add(um)
        db.flush()
        user_msg_id = um.id
        turn.user_message_id = user_msg_id

        # 模型调用失败时只落用户这条：不往聊天记录里塞"（对话服务暂时不可用）"
        # 这种假回复，也不塞空字符串造成一个空气泡。失败由接口的 failed 字段报出去。
        if not turn.failed:
            am = Message(conversation_id=conversation_id, role='assistant',
                         # 回复也可能是"语音"：content 留空，文字放 transcript，
                         # 前端画成语音条，点一下才播
                         content='' if turn.reply_is_voice else turn.reply,
                         emotion='',
                         kind='voice' if turn.reply_is_voice else 'text',
                         transcript=turn.reply if turn.reply_is_voice else '',
                         origin=origin,
                         meta_json=trace_meta(turn))
            db.add(am)
            db.flush()
            turn.assistant_message_id = am.id

        db.add(EmotionLog(user_id=user_id, message_id=user_msg_id,
                          emotion=turn.emotion.emotion, score=turn.emotion.confidence))

        v = turn.voice
        db.add(VoiceEventLog(
            user_id=user_id, message_id=user_msg_id,
            source=v.get('source', 'baseline'), emotion=v.get('emotion', ''),
            confidence=turn.emotion.confidence, tone=v.get('tone', ''),
            pitch_semitones=v.get('pitch_semitones', 0.0), speed=v.get('speed', 1.0),
        ))
    # 记「没结束的话」：这一句以后可能就是明天主动开口的由头。
    # 纯规则、不调模型，失败也不影响这轮对话。
    try:
        with session_scope() as _db:
            _pid = (_db.query(Conversation.persona_id)
                    .filter(Conversation.id == int(conversation_id))
                    .scalar())
        if _pid:
            open_loops.observe(int(user_id), int(_pid), turn.user_text,
                               '' if turn.failed else (turn.reply or ''))
    except Exception as _exc:  # noqa: BLE001
        logger.warning('[open_loops] 记录失败：%s', _exc)
    return user_msg_id



async def respond(
    user_id: int,
    user_text: str,
    conversation_id: int | None = None,
    llm: BaseLLM | None = None,
    user_voice: dict[str, Any] | None = None,
    for_call: bool = False,
    origin: str = 'chat',
) -> Turn:
    """一次性返回完整回复。

    user_voice 用于语音消息：{audio, duration}。此时 user_text 是识别出来的
    文字（系统要靠它理解语义并生成回复），但落库时不作为消息正文显示。

    for_call=True 是通话专用的一档提速：历史只带最近 6 条、限制输出长度，
    并且**不再等记忆抽取**。记忆抽取是第二次大模型调用，要 1~2 秒，
    而它只影响「以后能不能想起来」，不影响这一句怎么回——通话里没理由
    让用户先等它写完。改成后台任务补写。

    历史条数是这条链上唯一还能压的大头：实测同一句问话，带 10 条历史
    think 3.19s、5 条 2.20s、3 条 1.57s（每条约 0.2~0.3s）。电话聊的是
    眼前这句，带 6 条够对上「刚才说到哪」，再多纯是拖慢首字。
    """
    _st = _t.perf_counter()
    turn, messages, conv_id = await asyncio.to_thread(
        prepare, user_id, user_text, conversation_id,
        (6 if for_call else HISTORY_TURNS))
    _p1 = _t.perf_counter()
    turn.origin = origin
    client = llm or get_llm()
    turn.llm_mode = 'mock' if client.is_mock else 'live'
    if user_voice:
        turn.user_voice = dict(user_voice)

    try:
        turn.reply = await client.chat(messages, max_tokens=(160 if for_call else 800))
    except Exception as exc:  # noqa: BLE001
        # 不能把异常文案当成"她的话"写进聊天记录：
        # 那会在对话里留下"（对话服务暂时不可用：HTTP 400…）"这种假回复，
        # 用户看到就以为是她回的。这里只标失败，由上层决定怎么呈现。
        turn.failed = True
        turn.failed_error = f'{type(exc).__name__}: {exc}'
        turn.reply = ''

    _p2 = _t.perf_counter()
    print(f'[stage] prepare={_p1-_st:.2f}s llm={_p2-_p1:.2f}s reply_len={len(turn.reply or "")}', flush=True)

    # 插件入口 3：回复文本。落库前的最后一道，可以改口吻、补口头禅、加过滤。
    turn.reply = plugin_host.run('on_reply', turn.reply,
                                 user_text=user_text,
                                 emotion=turn.emotion.emotion,
                                 persona=turn.persona) or turn.reply

    # 先拆 [voice] 标签，再交给 humanize 切气泡——顺序反了标签会被切进正文里。
    # spoken 非空表示模型明确要求「这句用语音发」，此时它必须是一条语音条。
    reply_body, spoken = split_voice_tag(turn.reply)
    turn.voice_text = spoken

    # 最后一道：把「一段书面话」切成「几条微信」。这一步是确定性的，
    # 不依赖模型配合，是拟人度的下限保障。
    turn.bubbles = humanize.humanize(spoken or turn.reply, style=turn.persona.get('style'),
                                     user_text=user_text)
    # 模型偶尔吐空串/纯标点，humanize 之后什么都没有 → 以前会落成一条空消息，
    # 聊天页里就是一个空气泡。兜一句最朴素的应答，别让她"发了个寂寞"。
    if not turn.failed and not [b for b in turn.bubbles if str(b).strip()]:
        turn.bubbles = ['嗯嗯']
        turn.reply = '嗯嗯'
    if turn.bubbles:
        if spoken:
            # 语音条只发一条：拆成多条会让「一条语音 = 一句话」这件事崩掉，
            # 而且音频是按整段 transcript 合成的，拆了字和声就对不上。
            turn.bubbles = ['，'.join(b for b in turn.bubbles if str(b).strip())]
        turn.delays = humanize.delays(turn.bubbles)
        turn.reply = '\n'.join(turn.bubbles)

    # 按她的作息给节奏加系数：活跃时段照常、在忙时慢一点、睡了要慢得多。
    turn.pace = clock_svc.pace((turn.persona or {}).get('style'))
    mult = float(turn.pace.get('multiplier') or 1.0)
    if mult != 1.0 and turn.delays:
        turn.delays = [round(min(15.0, d * mult), 1) for d in turn.delays]
    # 标签是硬要求：写了 [voice] 就必须发语音，不再掷骰子也不算长度 guard。
    turn.reply_is_voice = bool(spoken) or should_reply_by_voice(turn.reply, user_text)
    msg_id = persist(user_id, conv_id, turn)
    _v3_remember(user_id, turn)
    _touch_relationship(user_id, turn)
    _ = msg_id

    return turn


async def respond_call(
    user_id: int,
    user_text: str,
    conversation_id: int | None = None,
    llm: BaseLLM | None = None,
    user_voice: dict[str, Any] | None = None,
    origin: str = 'call',
) -> tuple[Turn, Any]:
    """通话专用入口：返回 (turn, audio_fut)。

    与 respond() 的差别只有两处：history_turns 压到 6（首字更快），
    并且把「第一个气泡的音频」放进一个 Future，让调用方一边推 bubble
    一边等首句音频，不必等全部气泡都合成完。
    """
    import asyncio

    turn = await respond(
        user_id, user_text, conversation_id,
        llm=llm, user_voice=user_voice, for_call=True, origin=origin)

    loop = asyncio.get_running_loop()
    audio_fut: asyncio.Future = loop.create_future()
    bubbles = [str(b) for b in (turn.bubbles or []) if str(b).strip()]
    if not bubbles:
        audio_fut.set_exception(RuntimeError('没有可合成的首句'))
        return turn, audio_fut

    first = bubbles[0]

    def _job() -> None:
        try:
            from app.services import tts_cloud
            from app.services import voice_clone as vc

            # 通话首句也要按「这一轮是哪一位」取音色；
            # 不传 persona 会落到全局默认行，听起来就是别人（例如当前 active 的人）。
            pid = (turn.persona or {}).get('persona_id')
            ctl = get_controller(user_id, int(pid) if pid else None)
            data, meta = vc.speak(first, ctl.resolve(), early=False)
            loop.call_soon_threadsafe(audio_fut.set_result,
                                     (tts_cloud.fit_wav(data), meta))
        except Exception as exc:  # noqa: BLE001
            loop.call_soon_threadsafe(audio_fut.set_exception, exc)

    loop.run_in_executor(None, _job)
    return turn, audio_fut


async def respond_stream(
    user_id: int,
    user_text: str,
    conversation_id: int | None = None,
    llm: BaseLLM | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """流式返回。先吐一条 meta（情绪/语音/检索），再吐增量文本，最后吐 end。"""
    turn, messages, conv_id = await asyncio.to_thread(
        prepare, user_id, user_text, conversation_id)
    client = llm or get_llm()
    turn.llm_mode = 'mock' if client.is_mock else 'live'

    yield {
        'type': 'meta',
        'conversation_id': conv_id,
        'emotion': turn.emotion.to_dict(),
        'voice': turn.voice,
        'refs': [{'source': str(r.get('source') or r.get('scene') or r.get('kind') or '')[:40],
                  'similarity': round(float(r.get('similarity') or r.get('score') or 0), 3)}
                 for r in turn.refs],
        'memories': [m['content'] for m in turn.memories],
        'persona': turn.persona,
        'crisis': turn.crisis,
        'llm_mode': turn.llm_mode,
    }

    buf: list[str] = []
    failed_error = ''
    try:
        async for piece in client.stream(messages):
            buf.append(piece)
            yield {'type': 'delta', 'text': piece}
    except Exception as exc:  # noqa: BLE001
        # 同理：不把异常文案拼进她的回复并落库，只把错误事件推给前端。
        failed_error = f'{type(exc).__name__}: {exc}'
        yield {'type': 'error', 'message': str(exc)}

    turn.reply = ''.join(buf)
    turn.failed = bool(failed_error) and not turn.reply.strip()
    turn.failed_error = failed_error
    # 流式场景下增量已经推出去了，插件改的是最终入库文本；
    # 想看见插件效果，要么用非流式接口，要么前端以 end 事件的 reply 为准。
    turn.reply = plugin_host.run('on_reply', turn.reply,
                                 user_text=user_text,
                                 emotion=turn.emotion.emotion,
                                 persona=turn.persona) or turn.reply
    # 流式下前端已经收到了带标签的增量文本，这里把标签拆掉、把语音内容单独记下来，
    # end 事件回的是干净文本，前端以它为准替换掉流式气泡即可。
    _body, _spoken = split_voice_tag(turn.reply)
    turn.voice_text = _spoken
    if _spoken:
        turn.reply = _spoken
        turn.bubbles = [_spoken]
    turn.reply_is_voice = bool(_spoken) or should_reply_by_voice(turn.reply, user_text)
    persist(user_id, conv_id, turn)
    _v3_remember(user_id, turn)
    _touch_relationship(user_id, turn)
    yield {'type': 'end', 'conversation_id': conv_id, 'reply': turn.reply,
           'saved_memories': turn.saved_memories,
           'reply_is_voice': turn.reply_is_voice,
           'assistant_message_id': turn.assistant_message_id,
           'bubbles': turn.bubbles,
           'failed': turn.failed, 'failed_error': turn.failed_error}


# --------------------------------------------------------------------------
# 音色配置管理
# --------------------------------------------------------------------------
def _ref_sample_rate(path: str) -> int:
    """读参考音频的采样率，读不到返回 0。相对路径按 uploads 锚定。"""
    if not path:
        return 0
    try:
        import wave as _w
        from app.services import voice_clone as _vc

        with _w.open(_vc.ref_to_abs(path), 'rb') as f:
            return int(f.getframerate())
    except Exception:
        return 0


def list_voice_configs(user_id: int) -> list[dict]:
    with session_scope() as db:
        rows = (db.query(VoiceConfig).filter(VoiceConfig.user_id == user_id)
                .order_by(VoiceConfig.id).all())
        if not rows:
            d = VoiceProfile()
            return [{'id': 0, 'name': d.name, 'gender': d.gender, 'speaker_id': d.speaker_id,
                     'pitch_semitones': d.pitch_semitones, 'speed': d.speed,
                     'character': d.character, 'is_active': 1, 'noise_scale': character_to_noise_scale(d.character)}]
        out = []
        for r in rows:
            is_clone = bool(r.clone_ref_wav and (getattr(r, 'cloud_voice_id', '') or ''))
            # 参考音频采样率：早期版本保存时把它降到了 16kHz，
            # 高频成分已经丢失，合成出来会有明显金属杂音。
            # 这里如实报出来，前端提示用户重新克隆 —— 代码改不了已丢失的信息。
            sr = _ref_sample_rate(r.clone_ref_wav) if is_clone else 0
            out.append({
                'id': r.id, 'name': r.name, 'gender': r.gender, 'speaker_id': r.speaker_id,
                'pitch_semitones': r.pitch_semitones, 'speed': r.speed, 'character': r.character,
                'is_active': r.is_active,
                'noise_scale': character_to_noise_scale(r.character),
                # 克隆音色：前端要据此显示"克隆"标签并允许重新上传参考音频
                'engine': r.engine or 'vits',
                'persona_id': r.persona_id,
                'is_clone': is_clone,
                'clone_ref_text': r.clone_ref_text or '',
                'clone_similarity': r.clone_similarity or 0.0,
                'reference_sr': sr,
                #: 采样率低于 44.1k 的参考音频音质会明显变差，建议重新克隆
                'low_quality': bool(is_clone and sr and sr < 44100),
            })
        return out


def save_voice_config(user_id: int, profile: VoiceProfile, activate: bool = True) -> int:
    p = profile.normalized()
    with session_scope() as db:
        if activate:
            db.query(VoiceConfig).filter(
                VoiceConfig.user_id == user_id, VoiceConfig.is_active == 1
            ).update({'is_active': 0})
        row = VoiceConfig(
            user_id=user_id, name=p.name, gender=p.gender, speaker_id=p.speaker_id,
            pitch_semitones=p.pitch_semitones, speed=p.speed, character=p.character,
            is_active=1 if activate else 0,
        )
        db.add(row)
        db.flush()
        cid = row.id
    if activate:
        reset_controller(user_id)
    return cid


def update_voice_config(user_id: int, config_id: int, profile: VoiceProfile) -> bool:
    p = profile.normalized()
    with session_scope() as db:
        row = db.query(VoiceConfig).filter(
            VoiceConfig.id == config_id, VoiceConfig.user_id == user_id
        ).first()
        if not row:
            return False
        row.name, row.gender, row.speaker_id = p.name, p.gender, p.speaker_id
        row.pitch_semitones, row.speed, row.character = p.pitch_semitones, p.speed, p.character
    reset_controller(user_id)
    return True


def activate_voice_config(user_id: int, config_id: int) -> bool:
    with session_scope() as db:
        row = db.query(VoiceConfig).filter(
            VoiceConfig.id == config_id, VoiceConfig.user_id == user_id
        ).first()
        if not row:
            return False
        db.query(VoiceConfig).filter(VoiceConfig.user_id == user_id).update({'is_active': 0})
        row.is_active = 1
    reset_controller(user_id)
    return True


def delete_voice_config(user_id: int, config_id: int) -> bool:
    with session_scope() as db:
        row = db.query(VoiceConfig).filter(
            VoiceConfig.id == config_id, VoiceConfig.user_id == user_id
        ).first()
        if not row:
            return False
        was_active = row.is_active
        db.delete(row)
    if was_active:
        reset_controller(user_id)
    return True


# --------------------------------------------------------------------------
# 主动发消息（11-10）：她不只是在被问的时候才出现
# --------------------------------------------------------------------------
#: 主动开口的几种由头。轮换着用，避免每天都是同一句"在干嘛"。
PROACTIVE_HINTS = (
    '你想起来一件小事，想跟对方说一句。',
    '你刚忙完一段，想找对方聊两句。',
    '你有点想对方了，但不想显得太黏。',
    '你看到/吃到一样东西，想跟对方分享一句。',
    '你心情有点闷，想找个熟人随便说一句。',
)

#: 用户报过「无厘头」的原句（m26633 第 12 项）：这类空心回应没有信息量，
#: 模型偶然吐出来就换一句，而不是发出去让人一脸问号。
PROACTIVE_BANNED = (
    '要的', '那你忙', '好的', '嗯嗯', '在吗', '在么', '忙吧', '你先忙',
)

#: 读起来像「在回对方的话」的句式——主动消息里出现就说明模型把它当提问了
PROACTIVE_REPLY_ISH = (
    '突然问', '你问这个', '怎么突然', '你说呢', '随便问问', '没有啦',
    '你刚才说', '你刚说',
)

#: 上一次主动消息的原文，用来防「同一句隔几天又说一遍」
#: 注意：这只是进程内兜底，重启即丢；真正的跨重启去重靠 ProactiveLog（见 _too_similar_to_recent）。
_LAST_PROACTIVE: dict[int, str] = {}

#: 主动消息去重：与最近 N 条比对，字面 bigram 相似或「同话题槽位」都判重复
PROACTIVE_DEDUP_N = 8
PROACTIVE_DEDUP_JACCARD = 0.28

#: 话题槽位 → 触发词。同一槽位反复说（刷到个视频→又刷到那个视频了）就是自我繁殖，
#: 哪怕字面加了「又/那个/了」变了 bigram，也按重复处理。
PROACTIVE_TOPIC_SLOTS: dict[str, tuple[str, ...]] = {
    'video': ('视频', '刷到', '翻到', '看到个'),
    'sleep': ('睡醒', '睡了', '睡觉', '眯一会'),
    'meal': ('吃了', '吃碗', '吃饭', '外卖', '泡了杯'),
    'work': ('加班', '上班', '实习', '毕设'),
}


def _zh_bigrams(text: str) -> set[str]:
    """中文按字 bigram、英文数字按词——判断「刷到个视频 / 又刷到那个视频了」这类同题材重复。"""
    import re as _re

    s = _re.sub(r'\s+', '', text or '')
    grams: set[str] = set()
    for i in range(len(s) - 1):
        pair = s[i:i + 2]
        if _re.match(r'[\u4e00-\u9fff]{2}', pair):
            grams.add(pair)
    for w in _re.findall(r'[a-zA-Z0-9]+', text or ''):
        grams.add(w.lower())
    return grams


def _topic_slots(text: str) -> set[str]:
    """一句话命中了哪些话题槽位（如 video/meal）。"""
    s = text or ''
    return {slot for slot, words in PROACTIVE_TOPIC_SLOTS.items()
            if any(w in s for w in words)}


def _too_similar_to_recent(user_id: int, persona_id: int, text: str) -> bool:
    """与数据库里最近 N 条主动消息比对；跨重启有效，防同一题材反复说。

    两道闸任一命中即重复：
      1. 中文 bigram Jaccard ≥ 0.28（字面换词但仍相近）
      2. 命中同一个话题槽位（「刷到个视频 / 刚又刷到那个视频了」）
    """
    cur = set(_zh_bigrams(text))
    if not cur:
        return False
    cur_slots = _topic_slots(text)
    # 进程内那一条也带上（本轮刚生成、还没落库的旧文本）
    prev = _LAST_PROACTIVE.get(int(persona_id)) or ''
    recent = [prev] if prev else []
    try:
        from app.models import ProactiveLog

        with session_scope() as db:
            rows = (db.query(ProactiveLog.text)
                    .filter(ProactiveLog.user_id == int(user_id),
                            ProactiveLog.persona_id == int(persona_id))
                    .order_by(ProactiveLog.id.desc())
                    .limit(PROACTIVE_DEDUP_N).all())
            recent.extend(str(r[0] or '') for r in rows)
    except Exception:  # noqa: BLE001 - 去重失败不能挡住发消息
        return False
    for old in recent:
        og = set(_zh_bigrams(old))
        if og:
            union = cur | og
            if union and len(cur & og) / len(union) >= PROACTIVE_DEDUP_JACCARD:
                return True
        if cur_slots and (cur_slots & _topic_slots(old)):
            return True
    return False


def _proactive_ctx(user_id: int, conv_id: int, persona_id: int, hint: str) -> tuple[str, list[str]]:
    """把「刚才聊到哪了」拼进提示词。

    原来只给一个由头、不给上下文，于是经常出现前后矛盾：
    上一句说「在河边转了转」，下一句突然问「河边凉快不」——
    她像失忆一样重新开场。这里把最近几条对话按「你/对方」写回去。

    2026-11-30 补：还要把「昨晚没说完的事」带时间摆进来，并强制三条规矩，
    否则会出现「昨晚说头发湿着，今早说头发总算干了」这种时空错位（用户 m13933 第 1 条）。
    """
    rows = load_history(conv_id, limit=8)
    lines: list[str] = []
    for m in rows[-8:]:
        who = '对方' if str(m.get('role')) == 'user' else '你'
        body = str(m.get('content') or '').replace('\n', ' ').strip()
        if body:
            lines.append(f'{who}：{body[:60]}')
    ctx = ''
    if lines:
        ctx += '\n【你们刚才聊到】\n' + '\n'.join(lines[-6:])

    # 「没接上的话」：带锚点时间，只在窗口内出现（自解型 48h / 等对方 72h / 外部事件 7d）
    loop_block, loop_ids = open_loops.prompt_block(int(user_id), int(persona_id))
    if loop_block:
        ctx += loop_block

    prev = _LAST_PROACTIVE.get(int(persona_id)) or ''
    if prev:
        ctx += f'\n【上一次你先开口说的话】{prev[:80]}\n这次别重复它，也别和上面对话自相矛盾。'
    ctx += (
        '\n【怎么写才不显得无厘头】'
        '\n- 必须接上刚才的话题，或者说一件**具体的**小事（几点、去了哪、吃了什么、看到什么）。'
        '\n- 不要用「要的」「那你忙」「好的」「嗯嗯」这种空心回应；不要连续追问。'
        '\n- 不确定对方在忙什么就别替对方编，直接说自己的事。'
        '\n- 一句到两句，按你自己的说话习惯。'
    )
    if loop_block:
        ctx += (
            '\n【接「没接上的话」的三条硬规矩】'
            '\n1. 要用它，必须先把时间说清楚（「你昨晚说…」「昨晚那事儿…」），'
            '不能把昨晚的事当成此刻正在发生的事。'
            '\n2. 不知道现在怎么样，只能用疑问或猜测的语气（「今天该干了吧？」），'
            '不许把没说过的东西说成事实（比如原话只说湿着，不许编出「炸毛」）。'
            '\n3. 一件事只提一次；上面写过的旧话不要每天翻出来重复。'
            '\n（如果你不想接这些旧话，就顺着【你们刚才聊到】说一句自己的小事，不要硬接。）'
        )
    return ctx, loop_ids


async def proactive_say(user_id: int, persona_id: int, hint: str = '',
                        conversation_id: int | None = None) -> dict:
    """她主动说一句。返回 {ok, text, bubbles, conversation_id, message_id, error}。

    与 respond() 的区别：没有用户输入，所以要自己给出一个由头，
    而且绝不能落一条 user 消息——聊天记录里凭空出现"用户说的话"是最脏的数据。
    """
    from app.models import Conversation, Message

    from app.services import persona as persona_svc

    active = persona_svc.get_active_persona(user_id)
    if not active or int(active['id']) != int(persona_id):
        return {'ok': False, 'error': 'persona not active'}

    with session_scope() as db:
        conv = None
        if conversation_id:
            conv = db.query(Conversation).filter(
                Conversation.id == conversation_id,
                Conversation.user_id == user_id).first()
        if conv is None:
            conv = (db.query(Conversation)
                    .filter(Conversation.user_id == user_id,
                            Conversation.persona_id == persona_id)
                    .order_by(Conversation.id.desc()).first())
        if conv is None:
            conv = Conversation(user_id=user_id, title='ta先开的口',
                                persona_id=persona_id)
            db.add(conv)
            db.flush()
        conv_id = conv.id

    history = load_history(conv_id, limit=8)
    head, info = persona_svc.build_persona_prompt(active, hint or '')
    now_block = clock_svc.prompt_block((active or {}).get('style'))
    ctx, loop_ids = _proactive_ctx(int(user_id), conv_id, persona_id, hint)
    instruction = (
        '\n【现在轮到你主动开口】对方**没有**发消息，也没有问你任何问题。'
        f'\n由头：{hint or PROACTIVE_HINTS[0]}'
        f'{ctx}'
        '\n只发一条很短的话，像真的在微信上突然找对方；'
        '\n**只写一条消息，不要换行，不要自问自答，也不要替对方说话**；'
        '\n不要打招呼式地"在吗"，直接说事；不要解释你为什么发消息。'
        '\n【不许说半截话】如果提到"刷到个视频/看到个东西/听到首歌"这类动作，'
        '必须顺带一句说清**具体是什么**（讲什么的、好笑在哪、为什么想到对方），'
        '别只扔一句"刚又刷到那个视频了"就完了——对方没法接。'
        '没具体内容可说就换一件别的真实小事，不要编"那个视频"这种没有前文的指代。'
        '\n注意：上面【你们刚才聊到】只是参考，不是你要回答的新消息。'
    )
    # 关键：不要把 history 作为对话轮次接进来。
    # 接了的话，最后一条永远是「对方」说的话，模型就会把它当成问题来回答——
    # 实测出来的「咋突然问这个」「没有啦 就随便问问」都是这么来的。
    messages = [
        {'role': 'system', 'content': head + '\n' + now_block + instruction},
        {'role': 'user', 'content': '（现在聊天框是空的，等你先说话。）'},
    ]

    client = get_llm()
    raw = ''
    # 空心回应 + 与近期主动消息同题材重复 → 重写；最多 3 次，仍重复就这次不发。
    for attempt in range(3):
        try:
            raw = await client.chat(messages, max_tokens=200)
        except Exception as exc:  # noqa: BLE001
            return {'ok': False, 'error': f'{type(exc).__name__}: {exc}'[:200]}
        flat = (raw or '').strip()
        # 一次写好几行的，基本都是模型在替对方说话（泡脚去嘛 / 要得 / 水烧上啦 …），
        # 发出去就成了自言自语，所以按「不合格」重来。
        multiline = len([x for x in raw.splitlines() if x.strip()]) >= 2
        empty_ish = (not flat or len(flat) < 4
                     or multiline
                     or flat in PROACTIVE_BANNED
                     or any(w in flat for w in PROACTIVE_REPLY_ISH))
        dup = (not empty_ish) and _too_similar_to_recent(int(user_id), int(persona_id), flat)
        if not empty_ish and not dup:
            break
        if attempt == 2:
            reason = '和最近主动消息太像，这次不发' if dup else '模型只回了空心话/接话，这次不发'
            return {'ok': False, 'error': reason}
        hint_text = ('这句和最近先开口说过的话太像了（比如「刷到个视频」反复说）。'
                     '换个**完全不同**的话题：说一件此刻真实的小事，或把刚才那件事的'
                     '具体内容/来龙去脉讲清楚；不要只说「刷到什么」「看到什么」就停。') if dup else (
                         '这句不行：要么太短没信息量，要么像在回我的话，'
                         '要么写成了一问一答。重写**一句话**，'
                         '说一件具体的小事（几点、去了哪、吃了什么、看到什么），'
                         '不要提问，不要替对方说话，不要换行。')
        messages.append({'role': 'assistant', 'content': flat or '（空）'})
        messages.append({'role': 'user', 'content': hint_text})

    text = plugin_host.run('on_reply', raw, user_text='', emotion='中性',
                           persona=info) or raw
    bubbles = humanize.humanize(text, style=(info or {}).get('style'), user_text='')
    bubbles = [str(b).strip() for b in bubbles if str(b).strip()]
    # 主动开口只说一句。humanize 会按换行/停顿拆成多个气泡，
    # 一旦模型写了问答，拆出来就是一串自言自语（用户截图里的五条）。
    bubbles = bubbles[:1]
    if not bubbles:
        return {'ok': False, 'error': '模型返回空'}
    text = bubbles[0]
    if text in PROACTIVE_BANNED or len(text) < 2:
        return {'ok': False, 'error': '句子没信息量，这次不发'}
    _LAST_PROACTIVE[int(persona_id)] = text[:120]

    # 主动找她也可以是语音：短句时按同一套概率决定，长句仍走文字。
    as_voice = should_reply_by_voice(text)
    with session_scope() as db:
        am = Message(conversation_id=conv_id, role='assistant',
                     content='' if as_voice else text,
                     emotion='', kind='voice' if as_voice else 'text',
                     transcript=text if as_voice else '',
                     origin='proactive')
        db.add(am)
        db.flush()
        msg_id = am.id

    # 这次主动开口用了哪条旧话，记下来：12 小时内不再重复提同一件（open_loops.active 会过滤）
    if loop_ids:
        try:
            touched = open_loops.mentioned_in(int(user_id), int(persona_id), text)
            if touched:
                open_loops.mark_mentioned(int(user_id), int(persona_id), touched)
        except Exception as exc:  # noqa: BLE001
            logger.warning('[open_loops] 标记已提失败：%s', exc)

    return {'ok': True, 'text': text, 'bubbles': bubbles, 'kind': 'voice' if as_voice else 'text',
            'conversation_id': conv_id, 'message_id': msg_id,
            'persona': {'id': persona_id, 'name': active.get('name')}}
