"""大语言模型客户端：可插拔设计，支持无 API Key 时降级到本地模拟实现。

设计意图：
  - 没有 API Key 时不应阻塞开发 —— MockLLM 让整条链路（RAG 注入 → 情绪识别 →
    记忆回注 → 生成）都能跑通并被测试，只是生成的文字不是真实智能回复。
  - 拿到 Key 后只需在 .env 填 LLM_API_KEY，get_llm() 自动切换到真实接口，
    业务代码一行都不用改。
  - 所有主流国产模型（DeepSeek / 智谱 / 通义）都提供 OpenAI 兼容接口，
    因此用同一个客户端 + 不同 base_url 即可适配，无需为每家写一个类。
"""
from __future__ import annotations

import json
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator

import httpx

from app.config import get_settings

settings = get_settings()

log = logging.getLogger(__name__)

#: 节点健康探测的缓存（node -> {at, ok}），避免每句都打一次 /health
_NODE_CACHE: dict = {}


class LLMError(RuntimeError):
    """调用大模型失败（网络、鉴权、限流等）。"""


class BaseLLM(ABC):
    name: str = 'base'
    is_mock: bool = False

    @abstractmethod
    async def chat(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.8,
        max_tokens: int = 800,
        reasoning_effort: str | None = None,
    ) -> str:
        """一次性返回完整回复。reasoning_effort 为 'none' 时关闭思考模式。"""

    @abstractmethod
    def stream(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.8,
        max_tokens: int = 800,
        reasoning_effort: str | None = None,
    ) -> AsyncIterator[str]:
        """流式返回增量文本。"""


# --------------------------------------------------------------------------
# 模拟实现：无 Key 时使用
# --------------------------------------------------------------------------
class MockLLM(BaseLLM):
    """本地模拟：不调用任何外部服务。

    它会把"编排层喂进来的上下文"回显出来，便于确认 RAG 检索、情绪识别、
    记忆回注三个环节是否都正确执行。**它不是真实回复生成。**
    """

    name = 'mock'
    is_mock = True

    async def chat(self, messages, *, temperature=0.8, max_tokens=800,
                   reasoning_effort=None) -> str:
        return self._compose(messages)

    async def stream(self, messages, *, temperature=0.8, max_tokens=800,
                     reasoning_effort=None) -> AsyncIterator[str]:
        import asyncio

        text = self._compose(messages)
        # 按标点切块，模拟流式效果
        buf = ''
        for ch in text:
            buf += ch
            if ch in '。！？，、；\n' or len(buf) >= 12:
                yield buf
                buf = ''
                await asyncio.sleep(0.01)
        if buf:
            yield buf

    def _compose(self, messages: list[dict[str, str]]) -> str:
        system = next((m['content'] for m in messages if m['role'] == 'system'), '')
        user = next((m['content'] for m in reversed(messages) if m['role'] == 'user'), '')

        n_ref = system.count('【参考')
        n_mem = system.count('【关于用户】')
        emotion = ''
        for line in system.splitlines():
            if line.startswith('当前用户情绪'):
                emotion = line.split('：', 1)[-1].strip()
                break

        parts = [
            f'（模拟模式）我听到你说的了：「{user[:40]}」。',
            '',
            '本回复由**模拟引擎**生成，用于验证系统链路，未调用真实大模型。',
            '链路自检：',
            f'  · 检索到参考资料：{n_ref} 条',
            f'  · 长期记忆注入：{"已注入" if n_mem else "无"}',
            f'  · 识别到用户情绪：{emotion or "无"}',
        ]
        return '\n'.join(parts)


# --------------------------------------------------------------------------
# OpenAI 兼容实现：DeepSeek / 智谱 / 通义等
# --------------------------------------------------------------------------
class OpenAICompatLLM(BaseLLM):
    """通过 OpenAI 兼容的 /chat/completions 接口调用云端模型。"""

    name = 'openai-compat'

    def __init__(self, api_key: str, base_url: str, model: str, timeout: int = 60):
        self.api_key = api_key
        self.base_url = base_url.rstrip('/')
        self.model = model
        self.timeout = timeout

    @property
    def _endpoint(self) -> str:
        # 有的服务 base_url 已含 /v1，有的没有
        if self.base_url.endswith('/v1') or '/v1/' in self.base_url:
            return f'{self.base_url}/chat/completions'
        return f'{self.base_url}/v1/chat/completions'

    @property
    def _headers(self) -> dict[str, str]:
        return {
            'Authorization': f'Bearer {self.api_key}',
            'Content-Type': 'application/json',
        }

    def _payload(self, messages, temperature, max_tokens, stream,
                 reasoning_effort: str | None = None) -> dict:
        body = {
            'model': self.model,
            'messages': messages,
            'temperature': temperature,
            'max_tokens': max_tokens,
            'stream': stream,
        }
        # 聊天场景要把「书面语的默认分布」压下去：
        # temperature 拉高打破高频句式，frequency/presence 只轻压机械复读
        # （超过 0.5 会把「哈」「嘛」这些正是风格信号的高频词也压没）。
        if settings.llm_dialogue_tuning:
            body['top_p'] = 0.95
            body['frequency_penalty'] = 0.25
            body['presence_penalty'] = 0.15
        eff = reasoning_effort if reasoning_effort is not None else settings.llm_reasoning_effort
        if eff:
            # DeepSeek-V4 系列默认开启思考模式；'none' 表示关闭
            body['reasoning_effort'] = eff
        return body

    async def chat(self, messages, *, temperature=0.8, max_tokens=800,
                   reasoning_effort=None) -> str:
        try:
            client = _client(self.timeout)
            resp = await client.post(
                self._endpoint,
                headers=self._headers,
                json=self._payload(messages, temperature, max_tokens, False,
                                   reasoning_effort),
            )
        except Exception as exc:  # noqa: BLE001
            raise LLMError(f'请求失败：{type(exc).__name__}: {exc}') from exc

        if resp.status_code != 200:
            raise LLMError(f'HTTP {resp.status_code}：{resp.text[:200]}')

        try:
            data = resp.json()
            msg = data['choices'][0]['message']
            content = msg.get('content') or ''
            if not content.strip():
                # 思考模式下 max_tokens 可能被思维链耗尽，正文为空
                rc = msg.get('reasoning_content') or ''
                raise LLMError(
                    f'模型正文为空（思维链 {len(rc)} 字）。'
                    '通常是因为 max_tokens 被思考过程占满，可减小 reasoning_effort 或加大 max_tokens'
                )
            return content
        except LLMError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise LLMError(f'响应解析失败：{resp.text[:200]}') from exc

    async def stream(self, messages, *, temperature=0.8, max_tokens=800,
                     reasoning_effort=None) -> AsyncIterator[str]:
        import httpx

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                async with client.stream(
                    'POST',
                    self._endpoint,
                    headers=self._headers,
                    json=self._payload(messages, temperature, max_tokens, True,
                                       reasoning_effort),
                ) as resp:
                    if resp.status_code != 200:
                        body = await resp.aread()
                        raise LLMError(f'HTTP {resp.status_code}：{body[:200].decode("utf-8", "ignore")}')

                    async for line in resp.aiter_lines():
                        if not line or not line.startswith('data:'):
                            continue
                        chunk = line[5:].strip()
                        if chunk == '[DONE]':
                            break
                        try:
                            obj = json.loads(chunk)
                            delta = obj['choices'][0].get('delta', {})
                            piece = delta.get('content')
                            if piece:
                                yield piece
                        except Exception:
                            continue
        except LLMError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise LLMError(f'流式请求失败：{type(exc).__name__}: {exc}') from exc




# --------------------------------------------------------------------------
# 连接复用
# --------------------------------------------------------------------------
_CLIENT = None
_CLIENT_LOOP = None


def _client(timeout: float = 60):
    """全局复用的 httpx.AsyncClient（keep-alive），按事件循环分开缓存。

    以前每问一句都新建一次客户端，等于每句都重付一次 DNS + TCP + TLS；
    在通话这条链上实测能省 0.3~0.5 秒。

    **必须按事件循环分开**：httpx 的连接池绑在创建它的循环上，
    主动消息调度线程是每个 tick 一个 asyncio.run（各自新循环），
    复用上一轮循环的客户端会报 RuntimeError: Event loop is closed。
    """
    import asyncio

    import httpx

    global _CLIENT, _CLIENT_LOOP
    loop = asyncio.get_running_loop()
    if _CLIENT is None or _CLIENT.is_closed or _CLIENT_LOOP is not loop:
        _CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=10.0),
            limits=httpx.Limits(max_keepalive_connections=8, max_connections=16),
            http2=False,
        )
        _CLIENT_LOOP = loop
    return _CLIENT

# --------------------------------------------------------------------------
# 工厂
# --------------------------------------------------------------------------
def _node_alive(node: str, ttl: float = 30.0) -> bool:
    """节点健康探测（30 秒缓存）。

    没有这个探测，「配了 URL 但节点没开」会表现为每一句都超时；
    有它就能安静退回进程内，并且让 /api/providers/topology 说实话。
    """
    now = time.time()
    if _NODE_CACHE.get('node') == node and now - _NODE_CACHE.get('at', 0) < ttl:
        return bool(_NODE_CACHE.get('ok'))
    ok = False
    try:
        r = httpx.get(node.rstrip('/') + '/health', timeout=2.5)
        ok = r.status_code == 200 and bool(r.json().get('ok'))
    except Exception:  # noqa: BLE001
        ok = False
    _NODE_CACHE.update({'node': node, 'at': now, 'ok': ok})
    return ok


def get_llm() -> BaseLLM:
    """按「独立推理节点 → 运行时选择 → 配置清单 → 老式 .env」的顺序取客户端。

    第 11 项：配了 `LLM_NODE_URL`（比如 http://127.0.0.1:8101）时，
    编排层完全不碰密钥——它只是转发到一个独立部署、可单独扩容的推理节点。
    有 key 用真实模型；没有就退回 MockLLM，保证整条链路仍然能跑。
    """
    from app.providers import llm_catalog

    node = (getattr(settings, 'llm_node_url', '') or '').strip()
    if node and _node_alive(node):
        # 节点用 OpenAI 兼容协议，密钥在节点上；编排层这里的 key 只是占位
        return OpenAICompatLLM(
            api_key='node',
            base_url=node.rstrip('/') + '/v1',
            model=settings.llm_model,
            timeout=settings.llm_timeout,
        )
    if node:
        # 节点没起来就退回进程内直连：演示时少一个崩溃点，
        # 但拓扑接口会如实显示「节点挂了」，不假装自己还在分离部署。
        log.warning('LLM 节点 %s 不可用，本轮退回进程内直连', node)

    entry = llm_catalog.get_entry()
    if entry:
        key = llm_catalog.key_of(entry)
        if not key:
            return MockLLM()
        return OpenAICompatLLM(
            api_key=key,
            base_url=entry.get('base_url') or settings.llm_base_url,
            model=entry.get('model') or settings.llm_model,
            timeout=settings.llm_timeout,
        )

    # 清单里没有（比如用户删了配置文件）——退回原来的单模型逻辑
    key = (settings.llm_api_key or '').strip()
    if not key:
        return MockLLM()
    return OpenAICompatLLM(
        api_key=key,
        base_url=settings.llm_base_url,
        model=settings.llm_model,
        timeout=settings.llm_timeout,
    )


def llm_status() -> dict:
    """供健康检查与前端展示当前大模型接入状态。"""
    from app.providers import llm_catalog

    info = llm_catalog.describe()
    key = (settings.llm_api_key or '').strip()
    if not info.get('ready'):
        return {
            'mode': 'mock',
            'ready': False,
            'provider': settings.llm_provider,
            'model': info.get('model'),
            'message': info.get('message') or '未配置 key，当前使用本地模拟引擎（可跑通链路，但不产生真实回复）',
        }
    masked = ''
    entry = llm_catalog.get_entry() or {}
    raw = llm_catalog.key_of(entry)
    if raw:
        masked = raw[:4] + '****' + raw[-2:] if len(raw) > 6 else '****'
    elif key:
        masked = key[:4] + '****' + key[-2:] if len(key) > 6 else '****'
    return {
        'mode': 'live',
        'ready': True,
        'provider': settings.llm_provider,
        'base_url': entry.get('base_url') or settings.llm_base_url,
        'model': info.get('model'),
        'api_key': masked,
        'message': '已接入真实大模型',
    }
