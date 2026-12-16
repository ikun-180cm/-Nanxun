"""聊天记录导入：把截图或文本转成可扮演的人格素材。

处理流水线：
    截图 / 文本
      ↓ 1. 提取消息（截屏走大模型图像理解，文本走格式解析）
    统一消息列表 [{speaker, content, ts}]
      ↓ 2. 多张截图合并去重（相邻截图常有重叠区域）
      ↓ 3. 并行抽取三条线
      ├─ 生活细节（关于目标对象）  → persona_facts
      ├─ 风格样例（对象如何回应）  → style_examples
      └─ 人格档案（汇总特征）      → personas
      ↓ 4. 向量入库
    可检索的人格知识库

隐私：全过程只在本机与已配置的大模型之间传输必要的文本片段，
不经过任何其它第三方；删除人格时会连同向量数据一并清除。
"""
from __future__ import annotations

import logging

import base64
import json
import re
from pathlib import Path
from typing import Any

from app.db import session_scope
from app.models import ImportJob, Persona
from app.services.llm import get_llm

#: 单张截图允许的最大体积（手机原图常见 3-15MB）
MAX_IMAGE_BYTES = 32 * 1024 * 1024
#: 一次抽取的最大消息数（避免单次请求过长）
BATCH_SIZE = 40
#: 素材抽取时每批送入多少条消息。长对话分批处理，保证全部内容都被覆盖。
EXTRACT_BATCH = 60

#: 送进视觉模型前把图片压到这个宽度上限。
#: 手机截图多为 1240x2772、原图 10MB 级别；转成 quality=82 的 JPEG 后
#: 通常只剩几百 KB，而文字依然清晰可读。
VISION_MAX_WIDTH = 1240
VISION_JPEG_QUALITY = 82

#: 长截图切片参数。
#: 手机"滚动截屏"生成的长图高度可达 2 万像素以上，直接送模型会被拒绝
#: （尺寸与比例超限），必须切段后分别识别，再靠重合去重拼回完整对话。
SLICE_HEIGHT = 1600          # 每段高度
SLICE_OVERLAP = 220          # 相邻段纵向重叠，避免把一条消息切两半
SLICE_WIDTH = 900            # 切段后缩放的宽度（文字仍清晰）
#: 超过此高度就按长截图处理
LONG_IMAGE_THRESHOLD = 2400


def slice_long_image(raw: bytes) -> list[bytes]:
    """把长截图切成若干段（JPEG 字节流），按从上到下的顺序返回。"""
    import io

    from PIL import Image

    im = Image.open(io.BytesIO(raw))
    if im.mode not in ('RGB', 'L'):
        im = im.convert('RGB')
    W, H = im.size
    step = SLICE_HEIGHT - SLICE_OVERLAP
    out: list[bytes] = []
    y = 0
    while y < H:
        y2 = min(y + SLICE_HEIGHT, H)
        seg = im.crop((0, y, W, y2))
        if W != SLICE_WIDTH:
            nh = max(1, int(seg.height * SLICE_WIDTH / W))
            seg = seg.resize((SLICE_WIDTH, nh), Image.LANCZOS)
        buf = io.BytesIO()
        seg.save(buf, format='JPEG', quality=85, optimize=True)
        out.append(buf.getvalue())
        if y2 >= H:
            break
        y += step
    return out


def image_size(raw: bytes) -> tuple[int, int]:
    import io

    from PIL import Image

    with Image.open(io.BytesIO(raw)) as im:
        return im.size


def _prepare_image(raw: bytes) -> bytes:
    """压缩截图后再送模型：显著降低体积与 token 开销，不影响文字识别。

    压缩失败不能影响主流程 —— 出错时直接返回原图。
    """
    try:
        import io

        from PIL import Image

        im = Image.open(io.BytesIO(raw))
        if im.mode not in ('RGB', 'L'):
            im = im.convert('RGB')
        if im.width > VISION_MAX_WIDTH:
            h = int(im.height * VISION_MAX_WIDTH / im.width)
            im = im.resize((VISION_MAX_WIDTH, h), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format='JPEG', quality=VISION_JPEG_QUALITY, optimize=True)
        out = buf.getvalue()
        return out if len(out) < len(raw) else raw
    except Exception:
        return raw

VISION_PROMPT = '''这是一张微信或QQ聊天记录的截图（可能是一张超长图的一部分）。请提取聊天内容。

【重要】微信会在对话中插入**时间分隔条**，形如「1月1日 00:08」「昨天 21:30」「星期三 14:20」。
这些是消息的真实发生时间，**必须保留**，不要当成界面元素忽略。

输出 JSON 数组，每个元素两种形态之一：
- 时间分隔条：{"kind":"time","label":"1月1日 00:08"}
- 一条消息：{"kind":"msg","speaker":"me"或"other","content":"消息文字"}

规则：
1. speaker 中 "me" 指绿色气泡（右侧，即手机主人），"other" 指白色气泡（左侧，对方）
2. 严格按截图中的先后顺序输出
3. 只输出 JSON 数组，不要任何解释文字，不要 markdown 代码块
4. **要忽略**：手机状态栏（时间/电量/信号）、输入框、底部相册详情、以及人为添加的标注文字
5. **要保留**：对话中的时间分隔条
6. 引用消息（气泡里带「某某：」开头的灰色引用块）只取引用内容本身，去掉「某某：」前缀
7. 非文字消息（图片/表情/语音/视频/转账）的 content 写成 [图片] / [表情] / [语音] / [视频]

示例：
[{"kind":"time","label":"1月1日 00:08"},{"kind":"msg","speaker":"me","content":"你好"},{"kind":"msg","speaker":"other","content":"你也好"}]'''


# ===========================================================================
# 一、从截图提取消息
# ===========================================================================
async def extract_messages_from_bytes(data: bytes) -> list[dict]:
    """识别一张图片（字节流）中的聊天消息。长截图切段后也走这个入口。"""
    client = get_llm()
    if client.is_mock:
        raise RuntimeError('截图识别需要接入真实大模型（当前为模拟模式），请先在 .env 配置 LLM_API_KEY')

    b64 = base64.b64encode(data).decode()
    messages = [{'role': 'user', 'content': [
        {'type': 'text', 'text': VISION_PROMPT},
        {'type': 'image_url', 'image_url': {'url': f'data:image/jpeg;base64,{b64}'}},
    ]}]
    text = await _vision_call(client, messages)
    return _parse_messages(text)


async def extract_from_image(path: str | Path, on_progress=None) -> list[dict]:
    """把一张截图转成消息列表。

    自动判断是否为长截图：是则切段后逐段识别，再靠重合去重拼回完整对话。
    """
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f'图片不存在：{p}')
    raw_bytes = p.read_bytes()
    if len(raw_bytes) > MAX_IMAGE_BYTES:
        raise ValueError(f'图片过大（{len(raw_bytes) / 1024 / 1024:.1f}MB），请压缩后重试')

    w, h = image_size(raw_bytes)
    if h <= LONG_IMAGE_THRESHOLD:
        return await extract_messages_from_bytes(_prepare_image(raw_bytes))

    segs = slice_long_image(raw_bytes)
    chunks: list[list[dict]] = []
    for i, seg in enumerate(segs, 1):
        if on_progress:
            on_progress(i, len(segs))
        try:
            chunks.append(await extract_messages_from_bytes(seg))
        except Exception as exc:
            # 单个切片失败不能拖垮整次导入：记下来跳过，其余照常
            print(f'[importer] 切片 {i}/{len(segs)} 识别失败，已跳过：'
                  f'{type(exc).__name__}: {str(exc)[:120]}')
    if not chunks:
        raise RuntimeError('全部切片都识别失败，请检查模型配置后重试')
    return merge_messages(chunks)


async def _vision_call(client, messages: list[dict]) -> str:
    import httpx

    body = {
        'model': client.model,
        'messages': messages,
        'temperature': 0.1,
        # 聊天里偶尔有很长的消息（有人贴整段小说），额度给足减少截断
        'max_tokens': 8000,
        'reasoning_effort': 'none',
    }
    async with httpx.AsyncClient(timeout=180) as hc:
        resp = await hc.post(client._endpoint, headers=client._headers, json=body)
    if resp.status_code != 200:
        raise RuntimeError(f'图像识别失败 HTTP {resp.status_code}：{resp.text[:200]}')
    d = resp.json()
    return (d['choices'][0]['message'].get('content') or '').strip()


def _strip_fence(text: str) -> str:
    t = text.strip()
    if t.startswith('```'):
        t = t.split('\n', 1)[1] if '\n' in t else t
        t = t.rsplit('```', 1)[0]
    return t.strip()


def _salvage_objects(raw: str) -> list[dict]:
    """从残缺的 JSON 文本里尽力救出完整的对象。

    聊天里偶尔会出现很长的消息（有人贴了一整段小说），JSON 容易被截断，
    直接 json.loads 会抛错。这里做一个括号配平的扫描：
    逐个取出完整的 {...} 分别解析，被截断的最后一个自然丢弃。
    """
    out: list[dict] = []
    depth = 0
    start = -1
    in_str = False
    esc = False
    for i, ch in enumerate(raw):
        if in_str:
            if esc:
                esc = False
            elif ch == '\\':
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == '{':
            if depth == 0:
                start = i
            depth += 1
        elif ch == '}':
            if depth > 0:
                depth -= 1
                if depth == 0 and start >= 0:
                    try:
                        obj = json.loads(raw[start:i + 1])
                        if isinstance(obj, dict):
                            out.append(obj)
                    except Exception as exc:
                        logging.getLogger(__name__).debug('忽略异常：exc', exc)
                    start = -1
    return out


def _parse_messages(text: str) -> list[dict]:
    """解析视觉模型返回的消息列表。

    兼容两种输出：
      新格式 {"kind":"time"|"msg", ...}  —— 会保留时间分隔条
      旧格式 {"speaker","content"}        —— 无时间信息
    """
    raw = _strip_fence(text)

    arr = None
    try:
        arr = json.loads(raw)
    except Exception:
        i, j = raw.find('['), raw.rfind(']')
        if i >= 0 and j > i:
            try:
                arr = json.loads(raw[i:j + 1])
            except Exception:
                arr = None

    if not isinstance(arr, list):
        # 容错：逐对象救援，能救多少算多少
        arr = _salvage_objects(raw)
        if not arr:
            raise ValueError(f'无法解析模型返回：{raw[:150]}')
        print(f'[importer] JSON 残缺，已救回 {len(arr)} 个对象')

    out: list[dict] = []
    for m in arr:
        if not isinstance(m, dict):
            continue
        kind = str(m.get('kind') or '').strip().lower()

        # 时间分隔条
        if kind == 'time' or ('label' in m and 'content' not in m):
            label = str(m.get('label') or '').strip()
            if label:
                out.append({'speaker': 'time', 'content': label})
            continue

        content = str(m.get('content') or '').strip()
        if not content:
            continue
        # 去掉引用消息里「某某：」的前缀（微信引用功能）
        content = re.sub(r'^[\u4e00-\u9fa5A-Za-z0-9_]{1,12}[：:]\s*', '', content)
        speaker = 'me' if str(m.get('speaker', '')).lower() in ('me', 'self', '我') else 'other'
        out.append({'speaker': speaker, 'content': content[:1000]})
    return out


# ===========================================================================
# 二、多张截图合并去重
# ===========================================================================
#: 小于此长度的重合不算重合，避免把"嗯""好"这类短消息的偶然相同误判为重叠
MIN_OVERLAP = 2
#: 单次比对的窗口上限
MAX_OVERLAP_SCAN = 80


def _keys(msgs: list[dict]) -> list[tuple[str, str]]:
    return [(m.get('speaker', ''), m.get('content', '')) for m in msgs]


def _best_overlap(a: list[dict], b: list[dict]) -> tuple[int, int, int]:
    """在 a 与 b 间寻找最长的一致片段，返回 (a 起点, b 起点, 长度)。

    为什么要找"任意位置"而不是只看"a 的尾 vs b 的头"：
    截图的重叠不一定是顺序滚动产生的。例如后一张截图拍得更靠上、
    把前一张的内容整段包含在中间，此时重合部分在 b 的中部而非头部，
    只看首尾会完全匹配不上。
    """
    ka, kb = _keys(a), _keys(b)
    best = (0, 0, 0)
    # i 表示 a 的起点：从后往前扫描，先把"尾部对齐"的常见情况找出来
    for i in range(len(ka)):
        if len(ka) - i <= best[2]:
            break
        for j in range(len(kb)):
            if len(kb) - j <= best[2]:
                break
            k = 0
            while (i + k < len(ka) and j + k < len(kb) and k < MAX_OVERLAP_SCAN
                   and ka[i + k] == kb[j + k]):
                k += 1
            if k > best[2]:
                best = (i, j, k)
    return best


def merge_messages(chunks: list[list[dict]]) -> list[dict]:
    """合并多张截图的消息，重合部分只保留一遍。

    对齐到最长一致片段后按「b 的前置新增 + a 全体 + b 的后置新增」拼接，
    这样同时覆盖两种常见情形：
      - 顺序滚动截图：a 的尾部 == b 的头部 → 等价于 a + b 的新增部分
      - 后一张更完整：a 整体落在 b 中间   → 等价于 b（含 a 遗漏的开头部分）
    拼接结果的长度恒为 len(a)+len(b)-k，不会凭空变多。
    """
    merged: list[dict] = []
    for chunk in chunks:
        if not chunk:
            continue
        if not merged:
            merged = list(chunk)
            continue

        i, j, k = _best_overlap(merged, chunk)
        if k < MIN_OVERLAP:
            # 找不到可靠的重合，视为两张互不相干的截图，直接顺次拼接
            merged = merged + list(chunk)
        else:
            merged = list(chunk[:j]) + merged + list(chunk[j + k:])
    return merged


# ===========================================================================
# 三、从消息抽取人格素材
# ===========================================================================
FACT_PROMPT = '''下面是两个人（"我" 和 "对方"）的聊天记录。
请从**对方**的发言中，抽取关于**对方本人**的长期有效信息。

【要抽取】对方自己的生活、处境、喜好、经历、与"我"的关系状态
  正例：正在准备考研 / 养了只猫叫年糕 / 上个月搬回成都 / 不喜欢早起

【不要抽取】以下三类都不要：
  1. 对这次对话本身的描述
     反例：对方询问我是否放假 / 对方觉得我放假晚 / 对方说这一年过得还行
  2. 寒暄、客套、打招呼
     反例：对方说新年快乐 / 对方说好久不见
  3. 关于"我"的信息
     反例：我正在准备考试

【判定标准】这条信息**过一个月再看是否依然成立且有意义**？不是就不要抽。

【时间】聊天记录里形如【1月1日 00:08】的是**时间分隔条**，表示它下面那些消息发生的时间。
每条信息都要判断它对应的时间，写成「月-日」形式（如 1月1日 / 1月15日）。
推断不出具体日期就写「未标注」。

输出格式：每行一条「类别|重要性|时间|内容」
- 类别只能是：life（生活）/ preference（喜好）/ event（经历）/ relation（关系）
- 重要性取 1 / 2 / 3：1=日常琐事，2=比较重要，3=重大事件或"第一次"类共同经历
- 时间取最近一个**在它上方**的时间分隔条；没有就写「未标注」
- 每条内容不超过 30 字，用陈述句，不要带"对方"二字
- 一条都没有就只回复「无」

示例：
【1月1日 00:08】
我：好久不见
对方：hi，好久不见
event|3|1月1日|与"我"在元旦重新联系上

聊天记录：
{chat}'''


STYLE_PROMPT = '''下面是两个人（"我" 和 "对方"）的聊天记录。
请抽取**对方**的说话风格特征。

要求：
1. 先用一行总结风格，格式：「风格|描述」，例如「风格|说话很短，常用省略号和逗号，很少用感叹号」
2. 再给出若干条有代表性的发言，格式：「样例|我：<我上一条说的话> => 对方：<对方真实的回应>」
3. 样例优先选择能体现语气、长度、用词习惯的
4. 最多 10 条样例
5. 只输出上述两种格式的行，不要其它内容

聊天记录：
{chat}'''


def _fmt_chat(msgs: list[dict], limit: int | None = None) -> str:
    """把消息列表渲染成给大模型看的文本。时间分隔条渲染成【…】保留下来。"""
    rows = msgs if limit is None else msgs[:limit]
    lines = []
    for m in rows:
        if m.get('speaker') == 'time':
            lines.append(f'【{m["content"]}】')
        else:
            who = '我' if m['speaker'] == 'me' else '对方'
            lines.append(f'{who}：{m["content"]}')
    return '\n'.join(lines)


def split_batches(msgs: list[dict], size: int = 60) -> list[list[dict]]:
    """按条数分批。长对话要分批抽取，否则只能覆盖到开头一小段。"""
    return [msgs[i:i + size] for i in range(0, len(msgs), size)]


def _dedup_facts(facts: list[dict]) -> list[dict]:
    seen, out = set(), []
    for f in facts:
        key = f['content'].strip()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(f)
    return out


def _time_labels() -> list[str]:
    from app.services.persona import TIME_LABELS

    return TIME_LABELS


def _parse_facts(text: str) -> list[dict]:
    """解析「类别|重要性|时间|内容」，兼容只有三段（旧格式）的输出。"""
    out = []
    for line in _strip_fence(text).splitlines():
        line = line.strip().lstrip('-·• ').strip()
        if not line or line == '无' or '|' not in line:
            continue
        parts = [p.strip() for p in line.split('|')]
        if len(parts) < 3:
            continue

        cat = parts[0] if parts[0] in ('life', 'preference', 'event', 'relation') else 'life'
        try:
            imp = float(re.sub(r'[^\d.]', '', parts[1]) or 1.0)
        except ValueError:
            imp = 1.0
        imp = min(3.0, max(1.0, imp))

        if len(parts) >= 4:
            time_hint, content = parts[2], '|'.join(parts[3:])
            time_hint = _clean_time_hint(time_hint, content)
        else:
            # 旧格式（无时间字段）
            content = '|'.join(parts[2:])
            time_hint = '未标注'

        content = content.strip()
        if len(content) >= 2:
            out.append({'content': content[:200], 'category': cat,
                        'importance': imp, 'time_hint': time_hint})
    return out


#: 形如 1月1日 / 01月01日 / 1月1号
_DATE_RE = re.compile(r'(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]')


def _clean_time_hint(hint: str, content: str) -> str:
    """规范时间字段：保留「1月1日」这类真实日期，其余退回关键词识别。"""
    h = (hint or '').strip()
    m = _DATE_RE.search(h)
    if m:
        return f'{int(m.group(1))}月{int(m.group(2))}日'
    # 时间字段里没给日期，但内容本身提到了
    m2 = _DATE_RE.search(content)
    if m2:
        return f'{int(m2.group(1))}月{int(m2.group(2))}日'
    from app.services.persona import detect_time_cue

    return detect_time_cue(content)


def _clean_utterance(text: str) -> str:
    """清理样例文本里混入的发言人前缀。

    模型有时会把对方连着说的几条写在一行，形如：
        「对方：好滴 对方：晚安啦」
    需要把中间的「对方：」去掉，否则样例会带上不自然的前缀。
    """
    t = re.sub(r'(?:对方|他|她)\s*[：:]\s*', '', text)
    t = re.sub(r'^(?:我)\s*[：:]\s*', '', t)
    return re.sub(r'\s+', ' ', t).strip()


def _parse_style(text: str) -> tuple[str, list[dict]]:
    style_desc, examples = '', []
    for line in _strip_fence(text).splitlines():
        line = line.strip().lstrip('-·• ').strip()
        if not line or '|' not in line:
            continue
        kind, _, rest = line.partition('|')
        kind, rest = kind.strip(), rest.strip()
        if kind == '风格' and rest:
            style_desc = _clean_utterance(rest)[:300]
        elif kind == '样例' and '=>' in rest:
            sit, _, utt = rest.partition('=>')
            sit = _clean_utterance(sit)
            utt = _clean_utterance(utt)
            if utt:
                examples.append({'situation': sit[:200], 'utterance': utt[:300]})
    return style_desc, examples[:10]


def _dedup_examples(examples: list[dict]) -> list[dict]:
    """按"对方说了什么"去重。

    多张截图有重叠区域时，同一句回应可能被配对到不同的上文，
    产生看起来不同、实则重复的样例。
    """
    seen: set[str] = set()
    out = []
    for e in examples:
        utt = (e.get('utterance') or '').strip()
        if not utt or utt in seen:
            continue
        seen.add(utt)
        out.append(e)
    return out


# ===========================================================================
# 四、主流程
# ===========================================================================
async def run_import(
    user_id: int,
    persona_id: int,
    image_paths: list[str] | None = None,
    messages: list[dict] | None = None,
    job_id: int | None = None,
) -> dict:
    """执行导入。image_paths 与 messages 二选一。"""
    from app.services import persona as persona_svc

    def progress(stage: str, **kw):
        if not job_id:
            return
        with session_scope() as db:
            j = db.get(ImportJob, job_id)
            if j:
                j.stage = stage
                for k, v in kw.items():
                    if hasattr(j, k):
                        setattr(j, k, v)

    try:
        # ---- 1. 提取消息 ----
        if image_paths:
            progress('识别截图')
            chunks = []
            n_img = len(image_paths)
            # 2026-11-27：本地 OCR 走独立 venv 的子进程，一次把整批图读完
            # （模型只加载一次）。失败返回 0，下面逐张走 extract_from_image，
            # 它会自己再挑一次 worker 或回退到大模型图像理解。
            try:
                from app.services import screenshot_ocr as _so
                if _so.probe_local_engine()[0]:
                    progress(f'识别截图 0/{n_img}（本地 OCR 批量预读）')
                    _so.local_prefetch(image_paths)
            except Exception as exc:  # noqa: BLE001
                print(f'[importer] 本地 OCR 预读失败，回退逐张：{type(exc).__name__}: {exc}')
            for i, path in enumerate(image_paths, 1):
                def cb(k, total, _i=i, _path=path):
                    progress(f'识别截图 {_i}/{n_img}（第 {k}/{total} 段）')

                progress(f'识别截图 {i}/{n_img}')
                chunks.append(await extract_from_image(path, on_progress=cb))
            msgs = merge_messages(chunks)
            progress(f'识别完成，合并后 {len(msgs)} 条消息')
        else:
            msgs = messages or []

        if not msgs:
            raise ValueError('没有提取到任何聊天消息')

        progress('抽取人格素材', total_messages=len(msgs), parsed_messages=len(msgs))

        client = get_llm()
        if client.is_mock:
            raise RuntimeError('抽取需要接入真实大模型，请先配置 LLM_API_KEY')

        # ---- 2. 抽取生活细节（长对话分批，全部覆盖）----
        progress('抽取生活细节')
        batches = split_batches(msgs, EXTRACT_BATCH)
        all_facts: list[dict] = []
        for bi, batch in enumerate(batches, 1):
            progress(f'抽取生活细节 {bi}/{len(batches)}')
            raw = await client.chat(
                [{'role': 'user', 'content': FACT_PROMPT.format(
                    tlabels=' / '.join(_time_labels()), chat=_fmt_chat(batch))}],
                temperature=0.2, max_tokens=1800, reasoning_effort='none',
            )
            got = _parse_facts(raw)
            all_facts.extend(got)
            if not got:
                head = (raw or '').strip()[:60]
                print(f'[importer] 第{bi}批未抽取到生活细节（模型返回 {head!r}）')
        facts = _dedup_facts(all_facts)
        print(f'[importer] 生活细节：{len(batches)} 批，原始 {len(all_facts)} 条，去重后 {len(facts)} 条')
        n_facts = persona_svc.add_facts(persona_id, facts, source='screenshot') if facts else 0
        progress('生活细节完成', extracted_facts=n_facts)

        # ---- 3. 抽取风格样例（同样分批）----
        progress('抽取说话风格')
        all_ex: list[dict] = []
        style_desc = ''
        for bi, batch in enumerate(batches, 1):
            progress(f'抽取说话风格 {bi}/{len(batches)}')
            raw = await client.chat(
                [{'role': 'user', 'content': STYLE_PROMPT.format(chat=_fmt_chat(batch))}],
                temperature=0.2, max_tokens=2000, reasoning_effort='none',
            )
            sd, ex = _parse_style(raw)
            if sd and not style_desc:
                style_desc = sd
            all_ex.extend(ex)
            if not ex:
                print(f'[importer] 第{bi}批未抽取到风格样例（模型返回 {(raw or "").strip()[:60]!r}）')
        examples = _dedup_examples(all_ex)
        print(f'[importer] 说话样例：{len(batches)} 批，原始 {len(all_ex)} 条，去重后 {len(examples)} 条')
        n_ex = persona_svc.add_examples(persona_id, examples) if examples else 0
        if style_desc:
            persona_svc.update_persona(user_id, persona_id, {'speaking_style': style_desc})
        progress('说话风格完成', extracted_examples=n_ex)

        # ---- 4. 更新统计 ----
        with session_scope() as db:
            p = db.get(Persona, persona_id)
            if p:
                stats = dict(p.source_stats or {})
                stats['messages'] = (stats.get('messages') or 0) + len(msgs)
                stats['images'] = (stats.get('images') or 0) + len(image_paths or [])
                # 蒸馏出来的素材天然属于「知识库 B」，顺手把创建方式标准，
                # 否则一个新建时选了 blank 的人格导完记录后还在啃外部语料。
                if (getattr(p, 'mode', '') or '') == 'blank':
                    p.mode = 'distill'
                    p.kb_scope = 'persona'
                p.source_stats = stats
            if job_id:
                j = db.get(ImportJob, job_id)
                if j:
                    j.status = 'done'
                    j.stage = '完成'
                    j.finished_at = __import__('datetime').datetime.now()

        # 蒸馏完立刻重建她自己的检索库，否则新导入的记录要等下次手动重建才生效
        try:
            from app.services import persona_kb

            kb = persona_kb.build(persona_id)
            print(f'[importer] 人格 {persona_id} 知识库重建：{kb.get("items")} 条')
        except Exception as exc:  # noqa: BLE001  库坏了不能把导入结果一起丢掉
            print(f'[importer] 知识库重建失败：{exc}')

        return {
            'messages': len(msgs),
            'facts': n_facts,
            'examples': n_ex,
            'speaking_style': style_desc,
        }

    except Exception as exc:  # noqa: BLE001
        if job_id:
            from datetime import datetime

            with session_scope() as db:
                j = db.get(ImportJob, job_id)
                if j:
                    j.status = 'failed'
                    j.error = f'{type(exc).__name__}: {exc}'
                    j.finished_at = datetime.now()
        raise


def create_job(user_id: int, persona_id: int, filename: str = '', fmt: str = 'screenshot') -> int:
    with session_scope() as db:
        j = ImportJob(user_id=user_id, persona_id=persona_id, filename=filename,
                      fmt=fmt, status='pending', stage='排队中')
        db.add(j)
        db.flush()
        return j.id


def get_job(user_id: int, job_id: int) -> dict | None:
    with session_scope() as db:
        j = db.query(ImportJob).filter(
            ImportJob.id == job_id, ImportJob.user_id == user_id
        ).first()
        if not j:
            return None
        return {
            'id': j.id, 'persona_id': j.persona_id, 'filename': j.filename,
            'fmt': j.fmt, 'status': j.status, 'stage': j.stage,
            'total_messages': j.total_messages, 'parsed_messages': j.parsed_messages,
            'extracted_facts': j.extracted_facts, 'extracted_examples': j.extracted_examples,
            'error': j.error,
            'created_at': j.created_at.strftime('%Y-%m-%d %H:%M') if j.created_at else '',
        }
