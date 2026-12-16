"""知识库检索接口：验证 RAG 检索链路可经 HTTP 调用。"""
from fastapi import APIRouter, Query
from pydantic import BaseModel

from app.rag import retriever

router = APIRouter(prefix='/kb', tags=['knowledge'])


class SearchRequest(BaseModel):
    query: str
    top_k: int = 5


@router.get('/search')
def search_get(
    query: str = Query(..., description='查询文本'),
    top_k: int = Query(5, ge=1, le=20),
) -> dict:
    hits = retriever.search(query, top_k)
    return {'query': query, 'count': len(hits), 'hits': hits}


@router.post('/search')
def search_post(req: SearchRequest) -> dict:
    hits = retriever.search(req.query, req.top_k)
    return {'query': req.query, 'count': len(hits), 'hits': hits}


@router.get('/context')
def context(query: str = Query(...), top_k: int = Query(5, ge=1, le=20)) -> dict:
    """返回拼接好的参考资料文本，供对话服务注入提示词。"""
    text = retriever.build_context(query, top_k)
    return {'query': query, 'context': text, 'length': len(text)}
