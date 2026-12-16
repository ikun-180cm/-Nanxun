"""导入 / 蒸馏的执行流水线。

为什么单独一层
--------------
API 层只做「登记任务、立刻返回 job_id」，真正的活全在这里跑。
这里被 task_runner 丢进线程池，线程内自己起事件循环（asyncio.run），所以：
  * uvicorn 主循环不会被 OCR / 大模型调用 / pymysql 卡住（同步驱动尤其重要）
  * 每个阶段都往 import_jobs 写一次进度，刷新页面能接着看
  * 进程被杀，库里留下 status='running' + heartbeat_at，重启后能显示成"中断"

进度怎么记
----------
`import_jobs` 上有两套字段，分工明确：
  progress (0~100) + stage + stage_index/stage_total  → 画一根总进度条
  stages (JSON)  [{key,label,status,started_at,finished_at,note}] → 画阶段清单
两套都落库，所以刷新、换设备、重连都能还原到最后一次心跳的样子。

失败与重试
----------
失败时写 status='failed' + failed_stage + error，**已经落库的东西不回滚**：
OCR 成功但蒸馏挂了，重试只重跑蒸馏，不用再花一遍视觉调用的钱。
`params.images` 记着原图路径，重试导入时从磁盘找回来（不信任前端）。
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from app.config import get_settings
from app.db import session_scope
from app.models import ImportJob, ImportMessage, Persona
from app.services import distill as distill_svc
from app.services import screenshot_ocr
from app.services.task_runner import TaskCancelled

settings = get_settings()

#: 阶段定义：(key, 展示名, 该阶段结束时的进度)
IMPORT_STAGES = [('ocr', '识别截图', 65), ('structure', '结构化消息', 72),
                 ('store', '写入消息', 90), ('done', '完成', 100)]
DISTILL_STAGES = [('facts', '抽取事实', 45), ('style', '总结风格', 58),
                  ('examples', '挑选样例', 72), ('persist', '写入档案', 92),
                  ('done', '完成', 100)]
ALLOWED_EXT = {'.jpg', '.jpeg', '.png', '.webp', '.bmp'}


# ---------------------------------------------------------------------------
# 库操作
# ---------------------------------------------------------------------------
def _now() -> datetime:
    return datetime.now()


def _clock() -> str:
    return _now().strftime('%H:%M:%S')


def _get_job(job_id: int) -> dict | None:
    with session_scope() as db:
        job = db.get(ImportJob, job_id)
        return job.to_dict() if job else None


def _update(job_id: int, **fields) -> None:
    """逐字段写回 + 心跳。字段名写错静默忽略（进度写不进去也不该炸掉整个任务）。"""
    with session_scope() as db:
        job = db.get(ImportJob, job_id)
        if not job:
            return
        for key, value in fields.items():
            if hasattr(job, key):
                setattr(job, key, value)
        job.heartbeat_at = _now()


def _params(job_id: int, **kw) -> dict:
    """params 是 JSON 列，必须整体重新赋值才会被 SQLAlchemy 认成「变了」。"""
    with session_scope() as db:
        job = db.get(ImportJob, job_id)
        if not job:
            return {}
        data = dict(job.params or {})
        data.update(kw)
        job.params = data
        return data


def _stage(job_id: int, key: str, status: str, *, progress: int | None = None,
           note: str = '') -> None:
    """更新 stages 清单里某一项的状态，顺带推进总进度。"""
    with session_scope() as db:
        job = db.get(ImportJob, job_id)
        if not job:
            return
        rows = [dict(r) for r in (job.stages or [])]
        now = _clock()
        hit = None
        for r in rows:
            if r.get('key') == key:
                hit = r
                break
        if hit is None:
            hit = {'key': key, 'label': key, 'status': 'pending'}
            rows.append(hit)
        hit['status'] = status
        if status == 'running':
            hit['started_at'] = hit.get('started_at') or now
        if status in ('done', 'failed', 'skipped'):
            hit['finished_at'] = now
        if note:
            hit['note'] = note
        job.stages = rows
        if progress is not None:
            job.progress = max(0, min(100, int(progress)))
        job.heartbeat_at = _now()


def _enter(job_id: int, stages: list[tuple[str, str, int]], key: str) -> None:
    """进入某个阶段：更新总进度条 + 阶段清单 + 心跳。"""
    index = next((i for i, s in enumerate(stages) if s[0] == key), 0)
    label = next((s[1] for s in stages if s[0] == key), key)
    prev = stages[index - 1][2] if index > 0 else 3
    with session_scope() as db:
        job = db.get(ImportJob, job_id)
        if not job:
            return
        job.status = 'running'
        job.stage = label
        job.stage_index = index
        job.stage_total = len(stages)
        job.progress = max(job.progress or 0, prev)
        job.failed_stage = ''
        job.heartbeat_at = _now()
        if not job.stages:
            job.stages = [
                {'key': k, 'label': l, 'status': 'done' if i < index else 'pending'}
                for i, (k, l, _) in enumerate(stages)
            ]
    _stage(job_id, key, 'running', progress=prev)


def _leave(job_id: int, stages: list[tuple[str, str, int]], key: str,
           note: str = '') -> None:
    progress = next((s[2] for s in stages if s[0] == key), None)
    _stage(job_id, key, 'done', progress=progress, note=note)
    fields: dict = {'stage': next((s[1] for s in stages if s[0] == key), key),
                    'stage_index': next((i for i, s in enumerate(stages) if s[0] == key), 0)}
    if progress is not None:          # progress 是非空列，别写 None 进去
        fields['progress'] = progress
    _update(job_id, **fields)


def _fail(job_id: int, key: str, error: str) -> None:
    _stage(job_id, key, 'failed', note=error[:200])
    _update(job_id, status='failed', failed_stage=key, error=error[:500],
            finished_at=_now())


def _cancelled(job_id: int, key: str) -> None:
    _stage(job_id, key, 'skipped', note='已取消')
    _update(job_id, status='failed', failed_stage=key, error='任务已取消',
            finished_at=_now())


# ---------------------------------------------------------------------------
# 消息落库
# ---------------------------------------------------------------------------
def _save_messages(job_id: int, messages: list[dict]) -> int:
    """整体替换该任务的结构化消息（重跑幂等，不会翻倍）。"""
    with session_scope() as db:
        db.query(ImportMessage).filter(ImportMessage.job_id == job_id).delete(
            synchronize_session=False)
        for m in messages:
            db.add(ImportMessage(
                job_id=job_id,
                seq=int(m.get('seq') or 0),
                speaker=(m.get('speaker') or '')[:16],
                kind=(m.get('kind') or 'text')[:16],
                content=m.get('content') or '',
                ts=m.get('ts'),
                ts_raw=(m.get('ts_raw') or '')[:32],
                ts_est=1 if m.get('ts_est') else 0,
                image_index=int(m.get('image_index') or 0),
                score=float(m.get('score') or 0.0),
            ))
    return len(messages)


def job_messages(job_id: int) -> list[dict]:
    return distill_svc.load_messages(job_id)


def job_images(job: dict) -> list[str]:
    """原图在磁盘上的位置。优先用 params 里记的，找不到就扫目录。"""
    saved = [p for p in ((job.get('params') or {}).get('images') or []) if Path(p).is_file()]
    if saved:
        return saved
    d = Path(settings.upload_dir) / f'u{job.get("user_id")}' / 'import' / f'j{job.get("id")}'
    if not d.is_dir():
        return []
    return [str(p) for p in sorted(d.iterdir())
            if p.is_file() and p.suffix.lower() in ALLOWED_EXT]


# ---------------------------------------------------------------------------
# 导入任务
# ---------------------------------------------------------------------------
async def run_import_job(task, job_id: int) -> dict:
    """截图 → OCR → 结构化消息 → 入库。"""
    job = _get_job(job_id)
    if not job:
        return {'ok': False, 'error': '任务不存在'}

    paths = list(task.meta.get('paths') or []) or job_images(job)
    engine = (task.meta.get('engine') or (job.get('params') or {}).get('engine')
              or job.get('ocr_engine') or 'auto')
    if not paths:
        _fail(job_id, 'ocr', '没有可识别的截图')
        return {'ok': False, 'error': '没有可识别的截图'}

    _params(job_id, images=paths, engine=engine, mode='screenshot')
    _update(job_id, ocr_engine='', error='', total_messages=0, parsed_messages=0)
    _enter(job_id, IMPORT_STAGES, 'ocr')
    task.check()

    def on_image(done: int, total: int) -> None:
        task.check()
        pct = 3 + int(62 * done / max(total, 1))
        _update(job_id, stage=f'识别截图 {done}/{total}', progress=pct)

    try:
        # images_to_messages 是 async 的：OCR 要在线程里跑，靠 await 拿结果。
        # 少写一个 await 会得到 coroutine 对象，解包时报
        # TypeError: cannot unpack non-iterable coroutine object。
        messages, used_engine, warnings = await screenshot_ocr.images_to_messages(
            paths, engine=engine, on_image=on_image, cancel=task)
    except TaskCancelled:
        _cancelled(job_id, 'ocr')
        return {'ok': False, 'error': '任务已取消'}
    except Exception as exc:  # noqa: BLE001
        _fail(job_id, 'ocr', f'{type(exc).__name__}: {exc}')
        raise

    task.meta['warnings'] = warnings
    texts = [m for m in messages if (m.get('kind') or 'text') == 'text']
    her = [m for m in texts if m.get('speaker') == 'other']
    note = f'{len(messages)} 条（她的 {len(her)} 条）'
    _update(job_id, ocr_engine=used_engine or '', total_messages=len(messages))
    _params(job_id, engine_used=used_engine, warnings=warnings[:5])
    _leave(job_id, IMPORT_STAGES, 'ocr', note)

    _enter(job_id, IMPORT_STAGES, 'structure')
    task.check()
    _leave(job_id, IMPORT_STAGES, 'structure', note='说话人 / 时间已归一')
    _update(job_id, total_messages=len(messages))

    task.check()
    _enter(job_id, IMPORT_STAGES, 'store')
    _save_messages(job_id, messages)
    _leave(job_id, IMPORT_STAGES, 'store', note=f'写入 {len(messages)} 条')

    if job.get('persona_id'):
        with session_scope() as db:
            p = db.get(Persona, job['persona_id'])
            if p:
                stats = dict(p.source_stats or {})
                stats['screenshot_jobs'] = (stats.get('screenshot_jobs') or 0) + 1
                stats['last_import_at'] = _now().strftime('%Y-%m-%d %H:%M')
                p.source_stats = stats

    _leave(job_id, IMPORT_STAGES, 'done')
    _update(job_id, status='done', stage='完成', progress=100,
            parsed_messages=len(texts), finished_at=_now())
    return {'ok': True, 'messages': len(messages), 'text_messages': len(texts),
            'her_messages': len(her), 'engine': used_engine}


# ---------------------------------------------------------------------------
# 蒸馏任务
# ---------------------------------------------------------------------------
async def run_distill_job(task, job_id: int) -> dict:
    """结构化消息 → 事实 + 风格五维 + 成对样例 → 档案快照。"""
    job = _get_job(job_id)
    if not job:
        return {'ok': False, 'error': '任务不存在'}
    persona_id = job.get('persona_id')
    if not persona_id:
        _fail(job_id, 'facts', '任务没有绑定人格，无法蒸馏')
        return {'ok': False, 'error': '没有绑定人格'}

    with session_scope() as db:
        persona = db.get(Persona, persona_id)
        name = (persona.name if persona else '对方') or '对方'
        # 关系是蒸馏的先验：恋人才会盯称呼和共同经历，亲人才会盯家里的事
        relation = (persona.relation if persona else '') or ''

    messages = job_messages(job_id)
    if not messages:
        _fail(job_id, 'facts', '该任务还没有结构化消息，请先完成导入')
        return {'ok': False, 'error': '没有消息'}

    her_count = sum(1 for m in messages
                    if (m.get('kind') or 'text') == 'text' and m.get('speaker') == 'other')
    if her_count == 0:
        _fail(job_id, 'facts', '消息里没有「对方」的发言，检查截图或说话人归属')
        return {'ok': False, 'error': '没有对方的发言'}

    _update(job_id, error='', extracted_facts=0, extracted_examples=0)
    _params(job_id, persona_name=name, relation=relation)
    _enter(job_id, DISTILL_STAGES, 'facts')
    task.check()

    def on_batch(done: int, total: int, got: int) -> None:
        pct = 4 + int(38 * done / max(total, 1))
        _update(job_id, stage=f'抽取事实 {done}/{total}', progress=pct,
                extracted_facts=got)

    pairs: list[dict] = []
    facts: list[dict] = []
    style: dict = {}
    examples: list[dict] = []
    style_mode = 'rule'
    cur = 'facts'          # 出错时报「停在哪个阶段」用的

    try:
        # 自动抽记忆默认关掉：模型会把「聊到的话题」记成「她经历的事」，还会编。
        # 现在只抽人格与说话习惯，具体的事由用户在人格页手动补。
        if get_settings().import_extract_facts:
            facts = await distill_svc.extract_facts(messages, on_batch=on_batch,
                                                    cancel=task, name=name,
                                                    relation=relation)
            _leave(job_id, DISTILL_STAGES, 'facts', f'{len(facts)} 条')
            _update(job_id, extracted_facts=len(facts))
        else:
            _leave(job_id, DISTILL_STAGES, 'facts', '按设置跳过（记忆改为手动补）')
            _update(job_id, extracted_facts=0)

        task.check()
        cur = 'style'
        _enter(job_id, DISTILL_STAGES, 'style')
        pairs = distill_svc.build_turn_pairs(messages)
        style, style_mode = await distill_svc.build_style(messages, pairs, cancel=task,
                                                         name=name, relation=relation)
        _leave(job_id, DISTILL_STAGES, 'style',
               '大模型总结' if style_mode == 'llm' else '规则降级')
        _params(job_id, distill_mode=style_mode)

        task.check()
        cur = 'examples'
        _enter(job_id, DISTILL_STAGES, 'examples')
        examples = distill_svc.build_examples(pairs)
        _leave(job_id, DISTILL_STAGES, 'examples',
               f'{len(examples)} 条 / {len(pairs)} 轮')
        _update(job_id, extracted_examples=len(examples))

        task.check()
        cur = 'persist'
        _enter(job_id, DISTILL_STAGES, 'persist')
    except TaskCancelled:
        _cancelled(job_id, cur)
        return {'ok': False, 'error': '任务已取消'}
    except Exception as exc:  # noqa: BLE001
        _fail(job_id, cur, f'{type(exc).__name__}: {exc}')
        raise

    profile = distill_svc.compose_profile(
        persona_name=name, job_id=job_id, messages=messages, pairs=pairs,
        facts=facts, style=style, examples=examples, style_mode=style_mode)

    try:
        saved = distill_svc.persist_profile(
            persona_id=persona_id, job_id=job_id, profile=profile,
            facts=facts, examples=examples, replace_job=True,
            # 抽出来的事实先挂"待确认"，用户在导入最后一页勾选后才算入库。
            # 没确认就是没入库：不进检索、不进提示词，宁可白抽也不让她乱说。
            facts_source='distill_pending' if facts else 'distill')
    except Exception as exc:  # noqa: BLE001
        _fail(job_id, 'persist', f'{type(exc).__name__}: {exc}')
        raise

    _params(job_id, profile_id=saved['profile_id'], profile_version=saved['version'],
            distill_mode=style_mode, inserted={'facts': saved['facts'],
                                               'examples': saved['examples']})
    _leave(job_id, DISTILL_STAGES, 'persist', f'v{saved["version"]}')
    _leave(job_id, DISTILL_STAGES, 'done')
    _update(job_id, status='done', stage='完成', progress=100,
            extracted_facts=len(facts), extracted_examples=len(examples),
            finished_at=_now())
    return {'ok': True, 'profile_id': saved['profile_id'], 'version': saved['version'],
            'facts': saved['facts'], 'examples': saved['examples'],
            'produced': {'facts': len(facts), 'examples': len(examples)},
            'style_mode': style_mode}


# ---------------------------------------------------------------------------
# 重试策略
# ---------------------------------------------------------------------------
def retry_plan(job: dict) -> str:
    """这个任务重试时该重跑哪一段。

    OCR 花了钱也花了时间，只要消息已经在库里，就不用再识别一遍。
    """
    params = job.get('params') or {}
    if params.get('profile_id') and job.get('status') == 'done':
        return 'distill'
    if job.get('total_messages'):
        return 'distill'
    return 'import'


def recover_orphans() -> list[int]:
    """服务重启后，库里还写着 running / pending 的任务都是僵尸。

    内存里的线程已经跟着进程没了，状态却留在库里 —— 前端刷新就是永远转圈。
    启动时统一标成 failed，并保留 failed_stage，用户点「重试」就能接着跑。
    """
    fixed: list[int] = []
    with session_scope() as db:
        rows = (db.query(ImportJob)
                .filter(ImportJob.status.in_(('running', 'pending'))).all())
        for job in rows:
            job.status = 'failed'
            job.error = '服务重启导致任务中断，点「重试」可以从当前阶段继续'
            job.failed_stage = job.failed_stage or 'ocr'
            job.progress = max(job.progress or 0, 1)
            job.finished_at = _now()
            fixed.append(job.id)
    return fixed
