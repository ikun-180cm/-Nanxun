"""人格扮演接口：人格档案、生活细节、风格样例、遗忘管理。"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.api.deps import current_user
from app.models import User
from app.services import persona as persona_svc

router = APIRouter(prefix='/persona', tags=['persona'])


def _drop_voice_cache(user_id: int) -> None:
    """删/建人格时清掉语音控制器缓存。

    SQLite 在删掉最大 id 的行之后会把这个 id 再分配给新人格；
    语音控制器又是按 (user, persona_id) 在进程内缓存的，
    不清就会让「新建的人物」继承上一位同 id 人物的音色状态。
    """
    try:
        from app.services import chat as chat_svc

        chat_svc.reset_controller(user_id)
    except Exception as exc:  # noqa: BLE001
        print(f'[persona] 语音缓存清理失败（忽略）：{type(exc).__name__}: {exc}', flush=True)


def _forget_persona_files(persona_id: int) -> None:
    """清掉与人 id 绑定、但不在数据库里的那些旁路状态。

    主要防「id 被复用」：SQLite 会把最大 id 再分配给下一位新建的人物，
    残留的知识库 npz、桌宠形象配置都会跟着串过去。
    """
    from app.config import get_settings
    from app.services import deskpet

    try:
        vdir = Path(get_settings().vectordb_dir)
        for p in (vdir / f'persona_{int(persona_id)}.npz',
                  vdir / f'persona_{int(persona_id)}.tmp.npz'):
            if p.is_file():
                p.unlink()
    except Exception as exc:  # noqa: BLE001
        print(f'[persona] 知识库文件清理失败（忽略）：{type(exc).__name__}: {exc}', flush=True)
    try:
        deskpet.forget(int(persona_id))
    except Exception as exc:  # noqa: BLE001
        print(f'[persona] 桌宠配置清理失败（忽略）：{type(exc).__name__}: {exc}', flush=True)


def _require_own(persona_id: int, user: User) -> None:
    """persona 子资源归属校验：不是自己的东西一律 404，不泄露存在性。"""
    from app.db import SessionLocal
    from app.models import Persona

    with SessionLocal() as db:
        hit = db.query(Persona.id).filter(
            Persona.id == int(persona_id),
            Persona.user_id == int(user.id),
        ).first()
    if not hit:
        raise HTTPException(status_code=404, detail='人格不存在')


class PersonaIn(BaseModel):
    name: str = Field(min_length=1, max_length=32)
    relation: str = Field(default='', max_length=32)
    avatar: str = ''
    basic_info: dict | None = None
    personality: str = ''
    speaking_style: str = ''
    likes: list | None = None
    dislikes: list | None = None
    background: str = ''
    #: 创建方式：distill（导入聊天记录后蒸馏）/ prompt（自定义提示词）/ blank（空白）
    mode: str = Field(default='distill', max_length=16)
    #: prompt 模式的人设提示词
    custom_prompt: str = ''
    #: 知识库范围，留空按 mode 推导
    kb_scope: str = Field(default='', max_length=16)
    #: 'female' / 'male' / ''，决定提示词和界面用「她」还是「他」
    gender: str = Field(default='', max_length=16)


class PersonaPatch(BaseModel):
    """局部修改：只传要改的字段，其余保持原样。

    不能复用 PersonaIn —— 它给 mode 设了默认值 'distill'，整体 model_dump()
    传下来会被 update_persona 当成「把创建方式改成蒸馏」，顺手把 kb_scope 也改掉。
    """
    name: str | None = Field(default=None, min_length=1, max_length=32)
    relation: str | None = Field(default=None, max_length=32)
    avatar: str | None = None
    personality: str | None = None
    speaking_style: str | None = None
    background: str | None = None
    custom_prompt: str | None = None
    gender: str | None = Field(default=None, max_length=16)


class FactIn(BaseModel):
    content: str = Field(min_length=2)
    category: str = 'life'
    importance: float = 1.0


class ExampleIn(BaseModel):
    situation: str = ''
    utterance: str = Field(min_length=1)


@router.get('/personas')
def list_personas(user: User = Depends(current_user)) -> dict:
    items = persona_svc.list_personas(user.id)
    return {'count': len(items), 'items': items}


@router.post('/personas')
def create_persona(body: PersonaIn, user: User = Depends(current_user)) -> dict:
    # 没名字就建，列表里会出现一堆「未命名」，之后也没法认回是哪个。
    # 早期是 name or '未命名' 兜底，结果前端一次空提交就永久留下一个假名字。
    name = (body.name or '').strip()
    if not name:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, '先给 ta 起个名字再建')
    pid = persona_svc.create_persona(user.id, {**body.model_dump(), 'name': name})
    # 新档案可能复用到刚删掉的 id：先清掉与这个 id 绑定的旁路缓存/文件
    _drop_voice_cache(user.id)
    _forget_persona_files(pid)
    # 提示词模式没有语料可蒸馏，人设本身就是它唯一的知识。
    # 建完立刻建一次库，用户点「知识库」时看到的是 1 条，而不是 0 条。
    if (body.custom_prompt or '').strip():
        try:
            from app.services import persona_kb

            persona_kb.build(pid)
        except Exception as exc:  # noqa: BLE001
            print(f'[persona] 人设入库失败（忽略）：{type(exc).__name__}: {exc}', flush=True)
    return {'id': pid, 'message': '人格已创建并启用'}


@router.get('/personas/active')
def active_persona(user: User = Depends(current_user)) -> dict:
    p = persona_svc.get_active_persona(user.id)
    return {'persona': p, 'playing': bool(p)}


@router.get('/personas/trash')
def list_trash(user: User = Depends(current_user)) -> dict:
    """回收站：还没到期的人格（含剩余天数）。

    必须排在 /personas/{persona_id} 前面，否则 "trash" 会被当成 int 解析成 422。
    """
    return {'items': persona_svc.list_trash(user.id),
            'keep_days': persona_svc.TRASH_DAYS}


@router.get('/personas/{persona_id}')
def get_persona(persona_id: int, user: User = Depends(current_user)) -> dict:
    p = persona_svc.get_persona(user.id, persona_id)
    if not p:
        raise HTTPException(status.HTTP_404_NOT_FOUND, '人格不存在')
    return p


@router.get('/personas/{persona_id}/presence')
def persona_presence(persona_id: int, user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    """她现在在不在线：按蒸馏出来的活跃时段 + 系统当前时间算。

    前端聊天页头部用它显示「晚上 · 回得快」「这个点大概睡了」，
    也是"把现实时间搬进系统"最直接的可见结果。
    """
    p = persona_svc.get_persona(user.id, persona_id)
    if not p:
        raise HTTPException(status.HTTP_404_NOT_FOUND, '人格不存在')
    from app.services import clock as clock_svc

    pace = clock_svc.pace(p.get('style'))
    fest = clock_svc.festival()
    return {
        **pace,
        'label': clock_svc.presence_text(pace),
        'festival': (None if not fest else {'name': fest[0], 'greeting': fest[1]}),
    }


@router.put('/personas/{persona_id}')
def update_persona(persona_id: int, body: PersonaIn,
                   user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    data = body.model_dump()
    # PUT 是整份覆盖，但前端的 payload 里 gender 可能没带（老版本、或只改关系时），
    # 空串不等于「清空性别」——没传就不动，否则改一次关系就把性别冲掉了。
    if not (data.get('gender') or '').strip():
        data.pop('gender', None)
    if not persona_svc.update_persona(user.id, persona_id, data):
        raise HTTPException(status.HTTP_404_NOT_FOUND, '人格不存在')
    return {'id': persona_id, 'message': '已更新'}


@router.patch('/personas/{persona_id}')
def patch_persona(persona_id: int, body: PersonaPatch,
                  user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    """改名 / 改关系等局部字段；没传的字段一律不动。"""
    data = body.model_dump(exclude_none=True)
    if not data:
        return {'id': persona_id, 'message': '没有要改的字段'}
    if 'name' in data:
        data['name'] = data['name'].strip()
        if not data['name']:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, '名字不能是空的')
    if not persona_svc.update_persona(user.id, persona_id, data):
        raise HTTPException(status.HTTP_404_NOT_FOUND, '人格不存在')
    p = persona_svc.get_persona(user.id, persona_id)
    return {'id': persona_id, 'persona': p, 'message': '已更新'}


@router.delete('/personas/{persona_id}')
def delete_persona(persona_id: int, user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    """删除人格：先进回收站保留 3 天，期间可恢复，过期才连同数据永久删除。"""
    info = persona_svc.soft_delete_persona(user.id, persona_id)
    _drop_voice_cache(user.id)
    if not info:
        raise HTTPException(status.HTTP_404_NOT_FOUND, '人格不存在')
    return {**info,
            'message': f'已放进回收站，{info["keep_days"]} 天内可以恢复'}


@router.post('/personas/{persona_id}/restore')
def restore_persona(persona_id: int, user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    if not persona_svc.restore_persona(user.id, persona_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, '回收站里没有这个人格')
    return {'restored': persona_id, 'message': '人格已恢复'}


@router.delete('/personas/{persona_id}/permanent')
def purge_persona_forever(persona_id: int, user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    """回收站里的「彻底删除」：立刻硬删，不走 3 天等待。"""
    if not persona_svc.purge_persona(user.id, persona_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, '回收站里没有这个人格')
    _drop_voice_cache(user.id)
    _forget_persona_files(persona_id)
    return {'purged': persona_id, 'message': '已彻底删除，不可恢复'}


@router.post('/personas/{persona_id}/activate')
def activate(persona_id: int, user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    if not persona_svc.activate_persona(user.id, persona_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, '人格不存在')
    return {'active': persona_id}


@router.post('/personas/deactivate')
def deactivate(user: User = Depends(current_user)) -> dict:
    """退出扮演模式，回到通用陪伴。"""
    persona_svc.activate_persona(user.id, None)
    return {'active': None}


# ---------------- 生活细节 ----------------
@router.get('/personas/{persona_id}/facts')
def list_facts(persona_id: int, limit: int = 200,
               user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    items = persona_svc.list_facts(persona_id, limit=min(limit, 1000))
    return {'count': len(items), 'items': items}


@router.get('/personas/{persona_id}/facts/pending')
def list_pending_facts(persona_id: int,
                       user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    """蒸馏抽出来、还没经用户确认的事实。确认前它们不进检索、不进提示词。"""
    items = persona_svc.list_pending_facts(persona_id)
    return {'count': len(items), 'items': items}


class ConfirmFactsIn(BaseModel):
    keep_ids: list[int] = Field(default_factory=list)
    # 允许顺手改字：{事实id: 改过的内容}
    patch: dict[int, str] = Field(default_factory=dict)


@router.post('/personas/{persona_id}/facts/pending/confirm')
def confirm_pending_facts(persona_id: int, body: ConfirmFactsIn,
                          user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    return persona_svc.confirm_pending_facts(
        persona_id, body.keep_ids, {int(k): v for k, v in body.patch.items()})


@router.post('/personas/{persona_id}/facts')
def add_facts(persona_id: int, body: list[FactIn],
              user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    n = persona_svc.add_facts(persona_id, [b.model_dump() for b in body], source='manual')
    return {'added': n}


@router.get('/personas/{persona_id}/facts/search')
def search_facts(persona_id: int, query: str,
                 user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    items = persona_svc.recall_facts(persona_id, query, limit=8)
    return {'count': len(items), 'items': items}


class ProtectIn(BaseModel):
    protected: bool = True
    importance: float | None = None


@router.put('/personas/{persona_id}/facts/{fact_id}/protect')
def protect_fact(persona_id: int, fact_id: int, body: ProtectIn,
                 user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    """手动标注重要事件 —— 标注后永不参与遗忘清理。"""
    if not persona_svc.get_persona(user.id, persona_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, '人格不存在')
    if not persona_svc.set_protected(persona_id, fact_id, body.protected, body.importance):
        raise HTTPException(status.HTTP_404_NOT_FOUND, '记忆不存在')
    return {'fact_id': fact_id, 'protected': body.protected}


class FactEditIn(BaseModel):
    """校对记忆：只传要改的字段，没传的不动。"""
    content: str | None = None
    category: str | None = None
    time_hint: str | None = None
    importance: float | None = None


@router.put('/personas/{persona_id}/facts/{fact_id}')
def update_fact(persona_id: int, fact_id: int, body: FactEditIn,
                user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    """改一条记忆（蒸馏出来的内容是猜的，用户有最终解释权）。"""
    if not persona_svc.get_persona(user.id, persona_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, '人格不存在')
    if not persona_svc.update_fact(persona_id, fact_id, body.model_dump(exclude_none=True)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, '记忆不存在')
    return {'fact_id': fact_id, 'updated': True}


@router.delete('/personas/{persona_id}/facts/{fact_id}')
def delete_fact(persona_id: int, fact_id: int,
                user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    if not persona_svc.get_persona(user.id, persona_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, '人格不存在')
    if not persona_svc.delete_fact(persona_id, fact_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, '记忆不存在')
    return {'fact_id': fact_id, 'deleted': True}


class ExampleEditIn(BaseModel):
    situation: str | None = None
    utterance: str | None = None
    scene: str | None = None


@router.put('/personas/{persona_id}/examples/{example_id}')
def update_example(persona_id: int, example_id: int, body: ExampleEditIn,
                   user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    if not persona_svc.get_persona(user.id, persona_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, '人格不存在')
    if not persona_svc.update_example(persona_id, example_id,
                                      body.model_dump(exclude_none=True)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, '原话不存在')
    return {'example_id': example_id, 'updated': True}


@router.delete('/personas/{persona_id}/examples/{example_id}')
def delete_example(persona_id: int, example_id: int,
                   user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    if not persona_svc.get_persona(user.id, persona_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, '人格不存在')
    if not persona_svc.delete_example(persona_id, example_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, '原话不存在')
    return {'example_id': example_id, 'deleted': True}


@router.get('/key-moments')
def key_moments(persona_id: int | None = None,
                user: User = Depends(current_user)) -> dict:
    """列出受保护的关键节点（第一次/纪念日/用户标注）。"""
    facts = persona_svc.list_key_moments(user.id, persona_id)
    return {'count': len(facts), 'items': facts}


@router.get('/personas/{persona_id}/memory-page')
def memory_page(persona_id: int, user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    """「回忆」页数据：重点回忆 + 按时间线索 + 按类别。"""
    if not persona_svc.get_persona(user.id, persona_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, '人格不存在')
    return persona_svc.build_memory_page(user.id, persona_id)


# ---------------- 风格样例 ----------------
@router.get('/personas/{persona_id}/examples')
def list_examples(persona_id: int, limit: int = 200,
                  user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    items = persona_svc.list_examples(persona_id, limit=min(limit, 1000))
    return {'count': len(items), 'items': items}


@router.post('/personas/{persona_id}/examples')
def add_examples(persona_id: int, body: list[ExampleIn],
                 user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    n = persona_svc.add_examples(persona_id, [b.model_dump() for b in body])
    return {'added': n}


@router.get('/personas/{persona_id}/examples/search')
def search_examples(persona_id: int, situation: str,
                    user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    items = persona_svc.recall_examples(persona_id, situation, limit=5)
    return {'count': len(items), 'items': items}


# ---------------- 提示词预览与遗忘管理 ----------------
@router.get('/personas/{persona_id}/preview')
def preview_prompt(persona_id: int,
                   text: str = Query(min_length=1),
                   user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    """预览扮演提示词：便于确认三层知识是否都被正确检索到。"""
    p = persona_svc.get_persona(user.id, persona_id)
    if not p:
        raise HTTPException(status.HTTP_404_NOT_FOUND, '人格不存在')
    prompt, info = persona_svc.build_persona_prompt(p, text)
    return {'prompt': prompt, 'info': info}


@router.post('/forget')
def run_forget(persona_id: int | None = None, dry_run: bool = False,
               user: User = Depends(current_user)) -> dict:
    """执行遗忘曲线清理。dry_run=true 只报告不删除。

    必须指定 persona_id：早期版本允许不传，会遍历所有用户的人格删低保留率事实。
    """
    if not persona_id:
        raise HTTPException(status_code=400, detail='必须指定 persona_id')
    _require_own(persona_id, user)
    return persona_svc.run_forgetting(persona_id, dry_run=dry_run)


@router.get('/stats')
def stats() -> dict:
    return persona_svc.stats()


# ---------------- 危机关口 ----------------
@router.get('/crisis/status')
def crisis_status() -> dict:
    """危机关口状态：触发词数量、音乐是否就绪。

    说明：该功能为系统固定行为，使用者不可关闭。
    """
    from app.services import crisis as crisis_svc

    return crisis_svc.stats()


@router.post('/crisis/check')
def crisis_check(text: str) -> dict:
    """检测文本是否命中明确即死意图（调试与测试用）。"""
    from app.services import crisis as crisis_svc

    payload = crisis_svc.build_payload(text)
    return {
        'triggered': bool(payload),
        'detail': payload or {},
    }


# ===========================================================================
# 人格专属知识库（知识库 B）
# ===========================================================================
@router.get('/personas/{persona_id}/kb')
def kb_stats(persona_id: int, user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    """这个人格自己的检索库有多大、在哪。"""
    if not persona_svc.get_persona(user.id, persona_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, '人格不存在')
    from app.services import persona_kb

    info = persona_kb.stats(persona_id)
    p = persona_svc.get_persona(user.id, persona_id) or {}
    info['mode'] = p.get('mode')
    info['kb_scope'] = p.get('kb_scope')
    return info


@router.post('/personas/{persona_id}/kb/rebuild')
def kb_rebuild(persona_id: int, user: User = Depends(current_user)) -> dict:
    _require_own(persona_id, user)
    """重建这个人格的库。导入/蒸馏完成后会自动调一次，这里是手动兜底。"""
    if not persona_svc.get_persona(user.id, persona_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, '人格不存在')
    from app.services import persona_kb

    return persona_kb.build(persona_id)
