r"""截图 → 结构化消息：OCR 引擎可插拔 + 说话人归属 + 时间锚点。

引擎现状（2026-10 实测，结论写在这里免得以后又踩一遍）
--------------------------------------------------------
* **llm（默认，产品内唯一可用）**：把截图喂给当前配置的大模型，
  走 OpenAI 兼容的 /chat/completions 图像输入。
  实测 `deepseek-flash` 返回 200 并正确读出图上的 "12:30"，
  所以这条路在本机是通的，不需要额外装 OCR 库。
  代价：按张计费、每张 1~2 秒，且对密集小字不稳 —— 所以带切片重试（见 importer.slice_long_image）。
* **local（本机不可用，留接口）**：RapidOCR(PP-OCRv4 ONNX) 完全离线、免费、快，
  但 `backend/tools/wechat-tools/lib` 里那套是按 Python 3.12 装的 wheel
  （`_multiarray_umath.cp312-win_amd64.pyd`），而 backend 跑在 3.10.22，
  导入必然 ImportError。要用它得往 env\\grad 里装 rapidocr_onnxruntime + opencv（约 120MB），
  这违反「不引入重量级新依赖」的约束，因此默认关闭，只在检测到能导入时才启用。
  启用方式：`IMPORT_LOCAL_OCR_LIB=<pip --target 目录>` 或直接装进 backend 环境。

两条路的产物统一成同一种「原始消息」：`{'speaker': 'me'|'other'|'time'|'system', 'content': str}`，
再由 structurize() 变成带时间与序号的落库结构。换引擎不动下游一行代码。
"""
from __future__ import annotations

import logging

import os
import re
import sys
from datetime import datetime
import pathlib
from pathlib import Path

# ---------------------------------------------------------------------------
# 时间锚点
# ---------------------------------------------------------------------------
#: 截图里时间分隔条的可能写法。最后两条会先做「：→:」「全角空格→半角」归一。
TIME_PATTERNS = [
    ('full', re.compile(
        r'^(\d{4})年(\d{1,2})月(\d{1,2})日\s*(上午|下午|凌晨|中午|晚上)?\s*(\d{1,2}):(\d{2})$')),
    ('full', re.compile(
        r'^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\s*(上午|下午|凌晨|中午|晚上)?\s*(\d{1,2}):(\d{2})$')),
    ('md', re.compile(r'^(\d{1,2})月(\d{1,2})日\s*(上午|下午|凌晨|中午|晚上)?\s*(\d{1,2}):(\d{2})$')),
    ('md', re.compile(r'^(\d{1,2})[-/](\d{1,2})\s+(上午|下午|凌晨|中午|晚上)?\s*(\d{1,2}):(\d{2})$')),
    ('relative', re.compile(
        r'^(今天|昨天|前天|星期[一二三四五六日天]|周[一二三四五六日天])\s*'
        r'(上午|下午|凌晨|中午|晚上)?\s*(\d{1,2}):(\d{2})$')),
    ('time', re.compile(r'^(上午|下午|凌晨|中午|晚上)?\s*(\d{1,2}):(\d{2})$')),
]

#: 非文本气泡会被渲染成这些占位符（大模型按 VISION_PROMPT 的约定输出）
MEDIA_TOKENS = ('[图片]', '[表情]', '[语音]', '[视频]', '[位置]', '[文件]',
                '[链接]', '[转账]', '[红包]', '[动画表情]', '[聊天记录]', '[名片]')

#: 微信/QQ 的系统提示，居中灰字，既不是「我」也不是「对方」
SYSTEM_PATTERNS = [
    re.compile(r'撤回.{0,3}条?消息'),
    re.compile(r'拍了拍'),
    re.compile(r'加入了群聊'),
    re.compile(r'以下为新消息'),
    re.compile(r'以上是历史消息'),
    re.compile(r'你已添加了'),
    re.compile(r'开启了朋友验证'),
]

#: 大模型偶尔把「对方」「她」「右边」当 speaker 输出，统一映射回 me/other
SPEAKER_ALIASES = {
    'me': 'me', 'self': 'me', 'user': 'me', 'i': 'me', '我': 'me', '自己': 'me',
    'right': 'me', 'r': 'me', 'mine': 'me', '本人': 'me', '我方': 'me',
    'other': 'other', 'target': 'other', 'her': 'other', 'him': 'other',
    '对方': 'other', '她': 'other', '他': 'other', 'left': 'other', 'l': 'other',
    'friend': 'other', 'ta': 'other', 'TA': 'other',
    'time': 'time', 'timestamp': 'time', '时间': 'time', 'date': 'time',
    'system': 'system', '系统': 'system', 'notice': 'system',
}

_AMPM_HOUR = {'下午': 12, '晚上': 12, '中午': 12, '凌晨': 0, '上午': 0}


def normalize_speaker(raw: str | None, fallback: str = 'other') -> str:
    if not raw:
        return fallback
    return SPEAKER_ALIASES.get(str(raw).strip().lower(), SPEAKER_ALIASES.get(
        str(raw).strip(), fallback))


def _shift_hour(hour: int, ampm: str | None) -> int:
    """把「下午 3:20」这种写成 15:20；24 小时制原样返回。"""
    if not ampm or hour > 12:
        return hour
    shift = _AMPM_HOUR.get(ampm, 0)
    if ampm in ('下午', '晚上') and hour < 12:
        return hour + 12 if hour != 12 else 12
    if ampm == '中午' and hour < 12:
        return hour + 12 if hour != 12 else 12
    if ampm in ('上午', '凌晨') and hour == 12:
        return 0
    return hour + shift if shift else hour


def parse_time_anchor(text: str) -> dict | None:
    """把时间条文本解析成结构化锚点。

    返回 {raw, precision, ts, date_hint, hour, minute}：
      precision = full  -> ts 是精确 datetime（年月日时分齐全）
                  md    -> 只有月日，ts 为 None（年份不猜），date_hint='10-14'
                  relative -> "昨天 21:03"，ts 为 None，date_hint='relative'
                  time  -> 只有时分，ts 为 None，hour/minute 仍可用于统计作息
     认不出来返回 None。
    """
    if not text:
        return None
    t = re.sub(r'\s+', ' ', str(text)).replace('：', ':').strip()
    t = t.strip('【】[]()（） ')
    for kind, pat in TIME_PATTERNS:
        m = pat.match(t)
        if not m:
            continue
        g = m.groups()
        try:
            if kind == 'full':
                # 2026年10月14日 17:17 / 2026年10月14日 下午5:17 —— 两种都要认
                if len(g) >= 6:
                    y, mo, d, ampm, hh, mm = g[:6]
                    hour = _shift_hour(int(hh), ampm)
                else:
                    y, mo, d, hh, mm = g[:5]
                    hour = int(hh)
                if not (0 <= hour <= 23 and 0 <= int(mm) <= 59):
                    continue
                ts = datetime(int(y), int(mo), int(d), hour, int(mm))
                return {'raw': t, 'precision': 'full', 'ts': ts,
                        'date_hint': f'{int(y):04d}-{int(mo):02d}-{int(d):02d}',
                        'hour': ts.hour, 'minute': ts.minute}
            if kind == 'md':
                mo, d, ampm, hh, mm = g[:5]
                hour = _shift_hour(int(hh), ampm)
                if not (0 <= hour <= 23 and 0 <= int(mm) <= 59):
                    continue
                return {'raw': t, 'precision': 'md', 'ts': None,
                        'date_hint': f'{int(mo):02d}-{int(d):02d}',
                        'hour': hour, 'minute': int(mm)}
            if kind == 'relative':
                label, ampm, hh, mm = g[:4]
                hour = _shift_hour(int(hh), ampm)
                return {'raw': t, 'precision': 'relative', 'ts': None,
                        'date_hint': label, 'hour': hour, 'minute': int(mm)}
            if kind == 'time':
                ampm, hh, mm = g[:3]
                hour = _shift_hour(int(hh), ampm)
                if not (0 <= hour <= 23 and 0 <= int(mm) <= 59):
                    continue
                return {'raw': t, 'precision': 'time', 'ts': None,
                        'date_hint': '', 'hour': hour, 'minute': int(mm)}
        except (TypeError, ValueError):
            continue
    return None


def looks_like_time(text: str) -> bool:
    return parse_time_anchor(text) is not None


def detect_system(text: str) -> bool:
    return any(p.search(text or '') for p in SYSTEM_PATTERNS)


def detect_media(text: str) -> bool:
    t = (text or '').strip()
    return any(tok in t for tok in MEDIA_TOKENS) and len(t) <= 24


# ---------------------------------------------------------------------------
# 结构化
# ---------------------------------------------------------------------------
def structurize(raw: list[dict], *, image_index: int = 0) -> list[dict]:
    """把引擎吐出的「原始消息」整理成可落库的结构。

    做四件事：
      1. speaker 归一化（我/对方/时间/系统）
      2. 把伪装成消息的时间条识别成 kind='time' —— 大模型经常把 "10月14日 17:17"
         当成一条普通消息输出，不纠正的话它会变成「对方说：10月14日 17:17」
      3. 时间锚点解析：只有拿到「年月日 + 时分」才写 ts，其余保留原文不猜
      4. 给每条消息标 ts_est：时间继承自上方时间条，不是它自己的
    """
    out: list[dict] = []
    cur_date: str = ''          # 最近一个「有日期」的锚点，如 2026-10-14
    cur_full_ts: datetime | None = None
    seq = 0

    for m in raw or []:
        content = str(m.get('content') or '').strip()
        if not content:
            continue
        speaker = normalize_speaker(m.get('speaker'))
        score = float(m.get('score') or m.get('confidence') or 0.0)

        anchor = parse_time_anchor(content)
        # 时间条：显式 kind 或「内容长得就像时间」
        if speaker == 'time' or (anchor and (speaker in ('me', 'other') and len(content) <= 40)):
            anchor = anchor or {'raw': content, 'precision': 'time', 'ts': None,
                                'date_hint': '', 'hour': None, 'minute': None}
            if anchor.get('precision') == 'full' and anchor.get('ts'):
                cur_full_ts = anchor['ts']
                cur_date = anchor['date_hint']
            elif anchor.get('precision') == 'md':
                cur_date = anchor['date_hint']
                cur_full_ts = None
            out.append({
                'seq': seq, 'speaker': 'time', 'kind': 'time', 'content': content,
                'ts_raw': anchor['raw'], 'ts': anchor['ts'], 'ts_est': 0,
                'image_index': image_index, 'score': score,
            })
            seq += 1
            continue

        if detect_system(content):
            kind = 'system'
        elif detect_media(content):
            kind = 'media'
        else:
            kind = 'text'

        ts = None
        ts_est = 0
        # 时间继承：只有当锚点带完整日期时才敢给后续消息盖时间戳
        if cur_full_ts is not None and kind in ('text', 'media'):
            ts, ts_est = cur_full_ts, 1

        out.append({
            'seq': seq, 'speaker': speaker, 'kind': kind, 'content': content,
            'ts_raw': '', 'ts': ts, 'ts_est': ts_est,
            'image_index': image_index, 'score': score,
        })
        seq += 1
    return out


def renumber(messages: list[dict]) -> list[dict]:
    for i, m in enumerate(messages):
        m['seq'] = i
    return messages


def propagate_times(messages: list[dict]) -> list[dict]:
    """跨截图合并后重算时间继承。

    合并会把几张图的锚点和消息交错在一起，单图内算出来的 ts 就不再连续。
    规则（不猜年份，只做同一次对话内可以确定的事）：
      * 锚点带完整年月日 → 之后的每条都是这个时间（ts_est=1，界面显示"约"）
      * 锚点只有月日，但前面已经出现过带年份的锚点 → 用它补年份（ts_est=1）
      * 其余（"昨天 21:03"、"21:03"）→ 不给 ts，只保留原文，宁可空着也不编
    """
    year: int | None = None
    cur: datetime | None = None
    for m in messages:
        if m.get('kind') == 'time':
            anchor = parse_time_anchor(m.get('content') or '')
            m['ts_raw'] = (anchor or {}).get('raw') or m.get('content', '')
            if anchor and anchor.get('precision') == 'full' and anchor.get('ts'):
                cur = anchor['ts']
                year = cur.year
            elif anchor and anchor.get('precision') == 'md':
                mo, _, dd = (anchor.get('date_hint') or '').partition('-')
                try:
                    cur = datetime(year or 2000, int(mo), int(dd),
                                   int(anchor.get('hour') or 0), int(anchor.get('minute') or 0))
                except (TypeError, ValueError):
                    cur = None
                else:
                    cur = cur if year else None
            else:
                cur = None
            continue
        if m.get('kind') in ('text', 'media'):
            if cur is not None:
                m['ts'], m['ts_est'] = cur, 1
            else:
                m['ts'], m['ts_est'] = None, 0
    return messages


# ---------------------------------------------------------------------------
# 引擎探测
# ---------------------------------------------------------------------------
def _local_lib_paths() -> list[str]:
    paths = []
    env = os.environ.get('IMPORT_LOCAL_OCR_LIB', '').strip()
    if env:
        paths.append(env)
    # 2026-11-27：本地 OCR 装在独立 venv（`<工作区>\_paddle_venv`），
    # 与 backend/pylib 隔离——pylib 里再装东西会让 onnxruntime 与 torch 互相打死。
    # 这里直接按目录约定找，免得依赖「启动脚本有没有传环境变量」。
    here = Path(__file__).resolve()
    for cand in (
        here.parents[1] / 'envs' / '_paddle_venv' / 'Lib' / 'site-packages',
        here.parents[2] / 'envs' / '_paddle_venv' / 'Lib' / 'site-packages',
        here.parents[4] / '_paddle_venv' / 'Lib' / 'site-packages',
        here.parents[3] / '_paddle_venv' / 'Lib' / 'site-packages',
    ):
        if cand.is_dir():
            paths.append(str(cand))
            break
    # top-level 目录里若有人把 lib 放在 backend/site-packages，也认
    paths.append(str(here.parents[2] / 'site-packages'))
    return paths


def _ocr_worker() -> tuple[str, str]:
    """(venv python, worker script)。找不到时返回 ('', '')。

    2026-11-27 起，OCR 不再在后端进程内跑：anaconda 自带的 onnxruntime 1.23
    在本机 DLL 初始化失败，曾经把整个后端进程带崩。改成子进程批处理：
    模型只加载一次，一次识别一批图，后端只交换 JSON。
    """
    here = Path(__file__).resolve()
    worker = here.parents[2] / 'tools' / 'ocr_worker.py'
    for vpy in (
        here.parents[1] / 'envs' / '_paddle_venv' / 'Scripts' / 'python.exe',
        here.parents[2] / 'envs' / '_paddle_venv' / 'Scripts' / 'python.exe',
        here.parents[4] / '_paddle_venv' / 'Scripts' / 'python.exe',
        here.parents[3] / '_paddle_venv' / 'Scripts' / 'python.exe',
    ):
        if vpy.is_file() and worker.is_file():
            return str(vpy), str(worker)
    return '', ''



def _worker_env() -> dict:
    """子进程环境：必须剥掉 PYTHONPATH。

    后端用 PYTHONPATH 指向 backend/pylib，而 venv 是 --system-site-packages 建的；
    子进程继承 PYTHONPATH 后会去 import pylib 里的包，撞上 ACL 拒绝（
    PermissionError: ...pylib\\flatbuffers-...dist-info），worker 直接起不来。
    """
    import os as _os
    env = {k: v for k, v in _os.environ.items() if k.upper() != 'PYTHONPATH'}
    env['HEC_OCR_THREADS'] = _os.environ.get('HEC_OCR_THREADS', '3')
    env['OMP_NUM_THREADS'] = env['HEC_OCR_THREADS']
    return env

_WORKER_OK: tuple[bool, str] | None = None


_WARM_STARTED = False


def _warm_probe_async() -> None:
    """后台线程里跑一次自检：Paddle 首次要 20 秒左右，
    不能让 `/api/import/engine` 这种「进来先问一句」的接口干等。
    """
    global _WARM_STARTED
    if _WARM_STARTED:
        return
    _WARM_STARTED = True
    import threading

    threading.Thread(target=probe_local_engine, name='ocr-warm', daemon=True).start()


def probe_local_engine() -> tuple[bool, str]:
    """本地 OCR 能不能用。返回 (可用, 原因/路径)。

    只做「venv python + worker 脚本在不在」+ 一次 `--selftest` 的检查，
    绝不在本进程 import onnxruntime。
    """
    global _WORKER_OK
    if _WORKER_OK is not None:
        return _WORKER_OK
    vpy, worker = _ocr_worker()
    if not vpy:
        _WORKER_OK = (False, '没找到 _paddle_venv（本地 OCR 未安装）')
        return _WORKER_OK
    try:
        import subprocess
        cp = subprocess.run([vpy, worker, '--selftest'], capture_output=True, env=_worker_env(),
                            text=True, timeout=180, encoding='utf-8', errors='replace',
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if cp.returncode != 0:
            detail = (cp.stderr or cp.stdout or '').strip().splitlines()
            _WORKER_OK = (False, f'OCR 工作进程自检失败（{detail[-1] if detail else cp.returncode}）')
            return _WORKER_OK
        import json as _json
        info = _json.loads((cp.stdout or '{}').strip().splitlines()[-1])
        _WORKER_OK = (True, f'本地 PaddleOCR（paddle {info.get("paddle", "?")}）')
    except Exception as exc:  # noqa: BLE001
        _WORKER_OK = (False, f'OCR 工作进程不可用（{type(exc).__name__}: {exc}）')
    return _WORKER_OK


#: 一次批处理识别出来的原始框（path -> raw list），避免每张图都起进程
_RAW_CACHE: dict[str, list] = {}


def _run_worker_batch(vpy: str, worker: str, todo: list[str], work: Path, tag: str):
    """跑一个 worker 子进程，返回 (成功标记, 结果 dict)。"""
    import json as _json
    import subprocess
    inp = work / f'in_{tag}.json'
    outp = work / f'out_{tag}.json'
    inp.write_text(_json.dumps(todo, ensure_ascii=False), encoding='utf-8')
    try:
        cp = subprocess.run([vpy, worker, str(inp), str(outp)], capture_output=True,
                            env=_worker_env(), text=True, timeout=3600,
                            encoding='utf-8', errors='replace',
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except Exception as exc:  # noqa: BLE001
        print(f'[ocr] 批处理失败（{tag}）：{type(exc).__name__}: {exc}')
        return False, {}
    if cp.returncode != 0 or not outp.is_file():
        print(f'[ocr] 批处理退出码 {cp.returncode}（{tag}）：{(cp.stderr or "")[-300:]}')
        return False, {}
    try:
        return True, _json.loads(outp.read_text(encoding='utf-8'))
    except Exception as exc:  # noqa: BLE001
        print(f'[ocr] 批处理结果解析失败（{tag}）：{exc}')
        return False, {}


def local_prefetch(paths: list[str]) -> int:
    """批量预识别（给导入用）。返回成功张数；失败返回 0，调用方回退逐张。"""
    vpy, worker = _ocr_worker()
    if not vpy or not paths:
        return 0
    todo = [p for p in paths if p not in _RAW_CACHE]
    if not todo:
        return len(paths)
    # 注意：不能用系统 tempfile —— DSH 沙箱给 %TEMP% 的 ACL 是拒绝写入的，
    # 会抛 PermissionError: [Errno 13]。固定放在项目 runtime/ 下，随用随清。
    import uuid
    from concurrent.futures import ThreadPoolExecutor
    work = Path(__file__).resolve().parents[2] / 'runtime' / '_ocr_tmp' / uuid.uuid4().hex
    work.mkdir(parents=True, exist_ok=True)
    workers = int(os.environ.get('HEC_OCR_WORKERS', '0') or 0)
    if workers <= 0:
        workers = max(1, min(4, (os.cpu_count() or 4) // 4))
    slices = [todo[i::workers] for i in range(workers)] if workers > 1 else [todo]
    slices = [s for s in slices if s]
    data: dict = {}
    try:
        if len(slices) <= 1:
            ok, data = _run_worker_batch(vpy, worker, todo, work, '0')
        else:
            ok = True
            with ThreadPoolExecutor(max_workers=len(slices)) as pool:
                futs = [pool.submit(_run_worker_batch, vpy, worker, sl, work, str(i))
                        for i, sl in enumerate(slices)]
                for fut in futs:
                    good, part = fut.result()
                    ok = ok and good
                    data.update(part)
        if not data:
            return 0
    finally:
        try:
            for f in work.glob('*'):
                f.unlink(missing_ok=True)
            work.rmdir()
        except OSError as exc:
            logging.getLogger(__name__).debug('忽略异常：exc', exc)
    ok = 0
    for p, raw in data.items():
        if isinstance(raw, dict) and raw.get('error'):
            print(f'[ocr] {Path(p).name} 识别失败：{raw["error"]}')
            continue
        _RAW_CACHE[p] = raw or []
        ok += 1
    return ok


def engine_report() -> dict:
    """给前端/联调用的引擎现状：哪条路能用、为什么不能用。"""
    from app.services.llm import get_llm

    # 首次调用不阻塞：先起后台自检，本次先报「正在自检」
    if _WORKER_OK is None:
        _warm_probe_async()
        local_ok, local_note = False, '正在自检本地 OCR（首次约 20 秒，稍后刷新）'
    else:
        local_ok, local_note = _WORKER_OK
    client = get_llm()
    llm_ok = not getattr(client, 'is_mock', True)
    forced = (os.environ.get('IMPORT_OCR_ENGINE') or 'auto').strip().lower()

    if forced == 'off':
        chosen, note = 'off', 'IMPORT_OCR_ENGINE=off，不允许识别截图'
    elif forced == 'local' and local_ok:
        chosen, note = 'local', local_note
    elif forced == 'local':
        chosen, note = 'llm', f'请求 local 但不可用，已回退到大模型视觉：{local_note}'
    elif forced == 'llm' or not local_ok:
        chosen = 'llm'
        note = '大模型图像理解（当前模型：%s）' % getattr(client, 'model', '?')
        if not llm_ok:
            note = '当前是 Mock 模型，截图识别一定失败：请先在「模型」页配置 API Key'
    else:
        chosen, note = 'local', local_note

    return {
        'engine': chosen,
        'forced': forced,
        'llm': {'ready': llm_ok, 'model': getattr(client, 'model', ''),
                'endpoint': getattr(client, '_endpoint', '')},
        'local': {'ready': local_ok, 'note': local_note},
        'note': note,
        'cost': ('每张截图 1 次大模型图像调用，约 1~2 秒' if chosen == 'llm'
                 else '本地 CPU 推理，免费' if chosen == 'local' else ''),
    }


# ---------------------------------------------------------------------------
# 本地引擎（RapidOCR + 气泡底色判左右）
# ---------------------------------------------------------------------------
def _local_ocr_image(path: str | Path) -> list[dict]:
    """本地 OCR（PaddleOCR 子进程）识别一张截图。仅在 probe_local_engine() 为真时可用。

    说话人归属规则（沿用离线工具 wechat-tools\\ocr_batch.py 的结论）：
    优先看**气泡底色**（微信绿 = 我，灰 = 对方），只有判不出底色时才退回几何位置。
    按位置判会在长消息折行时出错：右气泡第二行的文字起点已经在中线左边。
    """
    import numpy as np
    from PIL import Image, ImageOps

    def _raw_for(p: str) -> list:
        if p not in _RAW_CACHE:
            local_prefetch([p])
        return _RAW_CACHE.get(p, [])

    img = Image.open(path).convert('RGB')
    width = img.size[0]
    arr = np.array(img)

    boxes = _local_boxes(_raw_for(str(path)))
    if boxes:
        mean = sum(float(r.get('score') or 0) for r in boxes) / len(boxes)
    else:
        mean = 0.0
    if mean < 0.62:  # 深色主题：白字黑底常被识别成低分，反色再来一次
        import uuid as _uuid
        tmp_dir = pathlib.Path(__file__).resolve().parents[2] / 'runtime' / '_ocr_tmp' / _uuid.uuid4().hex
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp = tmp_dir / 'invert.png'
        try:
            ImageOps.invert(img).save(tmp)
            alt = _local_boxes(_raw_for(str(tmp)))
        finally:
            try:
                tmp.unlink(missing_ok=True)
                tmp_dir.rmdir()
            except OSError as exc:
                logging.getLogger(__name__).debug('忽略异常：exc', exc)
        if alt:
            alt_mean = sum(float(r.get('score') or 0) for r in alt) / len(alt)
            if alt_mean > mean + 0.02:
                boxes, mean = alt, alt_mean

    lines = _local_group_lines(boxes)
    out: list[dict] = []
    for ln in lines:
        text = ln['text']
        anchor = parse_time_anchor(text)
        if anchor and abs((ln['x0'] + ln['x1']) / 2 - width / 2) < width * 0.18:
            out.append({'speaker': 'time', 'content': text, 'score': ln['score']})
            continue
        if detect_system(text):
            out.append({'speaker': 'system', 'content': text, 'score': ln['score']})
            continue
        side = _local_bubble_side(arr, ln)
        if side is None:
            cx = (ln['x0'] + ln['x1']) / 2
            side = 'other' if cx < width * 0.47 else 'me' if cx > width * 0.53 else 'other'
        out.append({'speaker': side, 'content': text, 'score': ln['score']})
    return out


_LOCAL_ENGINE = None


def _local_engine():
    """2026-11-27 起本地 OCR 一律走子进程（ocr_worker.py），

    本进程绝不再 import onnxruntime / paddle：anaconda 的 onnxruntime 1.23 在本机
    DLL 初始化失败会直接带走整个后端进程（已发生过两次）。
    """
    return None


def _local_boxes(result) -> list[dict]:
    boxes = []
    for item in result or []:
        try:
            box, text, score = item[0], item[1], item[2]
        except (TypeError, IndexError):
            continue
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        text = str(text).strip()
        if not text:
            continue
        boxes.append({'x0': min(xs), 'x1': max(xs), 'y0': min(ys), 'y1': max(ys),
                      'text': text, 'score': float(score)})
    return boxes


def _local_group_lines(boxes: list[dict], gap: float = 48.0) -> list[dict]:
    """同一行被 OCR 切成几段时拼回去（气泡里的换行不该产生新消息）。"""
    boxes = sorted(boxes, key=lambda b: (b['y0'], b['x0']))
    lines: list[dict] = []
    for b in boxes:
        for ln in lines:
            top, bot = max(ln['y0'], b['y0']), min(ln['y1'], b['y1'])
            h = min(ln['y1'] - ln['y0'], b['y1'] - b['y0'])
            if h > 0 and (bot - top) > 0.5 * h:
                near = (b['x0'] - ln['x1'] < gap) or (ln['x0'] - b['x1'] < gap)
                if near:
                    ln['parts'].append(b)
                    ln['x0'] = min(ln['x0'], b['x0'])
                    ln['x1'] = max(ln['x1'], b['x1'])
                    ln['y0'] = min(ln['y0'], b['y0'])
                    ln['y1'] = max(ln['y1'], b['y1'])
                    break
        else:
            lines.append({'parts': [b], 'x0': b['x0'], 'x1': b['x1'],
                          'y0': b['y0'], 'y1': b['y1']})
    for ln in lines:
        ln['parts'].sort(key=lambda p: p['x0'])
        ln['text'] = ''.join(p['text'] for p in ln['parts']).strip()
        ln['score'] = sum(p['score'] for p in ln['parts']) / len(ln['parts'])
    lines.sort(key=lambda l: l['y0'])
    return [l for l in lines if l['text']]


def _local_bubble_side(arr, ln) -> str | None:
    """气泡底色：微信绿 → me；中性灰 → other。判不出返回 None。"""
    import numpy as np

    y0 = int(max(0, ln['y0'] - 4))
    y1 = int(min(arr.shape[0], ln['y1'] + 4))
    x0 = int(max(0, ln['x0'] - 8))
    x1 = int(min(arr.shape[1], ln['x1'] + 8))
    if y1 <= y0 or x1 <= x0:
        return None
    patch = arr[y0:y1, x0:x1].reshape(-1, 3).astype(int)
    lum = patch.sum(axis=1)
    keep = patch[lum < np.percentile(lum, 60)]  # 丢掉发亮的字
    if len(keep) == 0:
        return None
    r, g, b = keep.mean(axis=0)
    if g - r > 8 and g - b > 4:
        return 'me'
    if abs(g - r) < 8:
        return 'other'
    return None


# ---------------------------------------------------------------------------
# 对外的统一入口
# ---------------------------------------------------------------------------
async def images_to_messages(
    paths: list[str | Path],
    *,
    engine: str = 'auto',
    on_image=None,
    cancel=None,
) -> tuple[list[dict], str, list[str]]:
    """多张截图 → 合并后的原始消息列表。

    返回 (messages, 实际使用的引擎, 警告列表)。
    on_image(i, total) 每张开始前回调一次；cancel 是 task_runner.BackgroundTask，
    每张图之间检查一次取消。
    """
    import asyncio

    from app.services import importer

    warnings: list[str] = []
    chosen = (engine or 'auto').lower()
    if chosen == 'auto':
        # 这里必须等自检结果，不能读 engine_report()：首次调用时自检还没跑完，
        # 报告会返回 llm，于是整批 748 张全走大模型视觉（一张一次调用，贵且慢）。
        ok, note = await asyncio.to_thread(probe_local_engine)
        chosen = 'local' if ok else 'llm'
        if not ok:
            warnings.append(f'本地 OCR 自检未通过，改走大模型视觉：{note}')
    if chosen == 'off':
        raise RuntimeError('OCR 已被禁用（IMPORT_OCR_ENGINE=off）')

    chunks: list[list[dict]] = []
    used = chosen
    total = len(paths)
    if chosen == 'local':
        # 先整批预识别：单张调 _local_ocr_image 会每张都起一次子进程（实测 ~30 s/张），
        # 400 张就要 3 小时；批量 worker 3 路并行 + 结果进 _RAW_CACHE 后每张只要一次查表。
        # 分批跑：每完成一小批就回调一次 on_image，页面进度条才会动（整批跑完才回调会像卡死）。
        step = max(1, min(48, int(os.environ.get('HEC_OCR_CHUNK', '24') or 24)))
        n_ok = 0
        for start in range(0, total, step):
            part = [str(p) for p in paths[start:start + step]]
            n_ok += await asyncio.to_thread(local_prefetch, part)
            if on_image:
                on_image(min(total - 1, start + len(part) - 1), total)
            print(f'[ocr] 预识别 {min(start + step, total)}/{total}', flush=True)
        print(f'[ocr] 批量预识别完成：{n_ok}/{total} 张', flush=True)
    for i, path in enumerate(paths):
        if cancel is not None:
            cancel.check()
        if on_image:
            on_image(i, total)
        if chosen == 'local':
            ok, note = probe_local_engine()
            if not ok:
                warnings.append(f'本地 OCR 不可用，已回退大模型：{note}')
                used = 'llm'
                chunk = await importer.extract_from_image(path)
            else:
                import asyncio

                raw = await asyncio.to_thread(_local_ocr_image, path)
                chunks.append(structurize(raw, image_index=i))
                continue
        else:
            chunk = await importer.extract_from_image(path)
        chunks.append(structurize(chunk, image_index=i))

    # merge_messages 只读 speaker/content，其余字段原样带过去，image_index 不会丢
    merged = importer.merge_messages(chunks) if chunks else []
    merged = renumber(propagate_times(merged))
    return merged, used, warnings

