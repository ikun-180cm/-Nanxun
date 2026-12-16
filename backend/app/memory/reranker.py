"""Cross-encoder 精排：联合编码 (query, passage)，能识别否定/语义相反。

旧实现是「同一条 bge-m3 再算一次余弦」（store.make_rerank），双编码器看不到
(query, passage) 的细粒度交互，实测「卤肉饭好不好吃」会把「就是单纯吃不下去」
也打到 0.66 以上。CrossEncoder 把两句拼在一起做全注意力，实测正例 0.994、
语义相反 0.024，区分度极大。

显存约束（实测）：RTX 3050 4GB 上 bge-m3 FP32 占 2.28GB，reranker FP32 占
2.27GB，两者 FP32 同进程 OOM（4.55GB > 4GB）。必须 FP16，共存 3.42GB。
"""
from __future__ import annotations

import threading
from pathlib import Path

_MODEL = None
_LOCK = threading.Lock()

# modelscope 下载后实际路径多套了一层 models/；用相对项目根的路径更可移植。
_MODEL_PATH = Path(__file__).resolve().parents[2] / (
    'models/models/AI-ModelScope--bge-reranker-v2-m3/snapshots/master')
# 兼容旧环境：若上面路径不存在，退回模型名让 sentence-transformers 自己找缓存。
MODEL_PATH = str(_MODEL_PATH) if _MODEL_PATH.is_dir() else 'BAAI/bge-reranker-v2-m3'

# cross-encoder 挂掉时的降级分：必须能让 abstain_decision 放行，否则
# 全 0.0 会因 < ABSTAIN_MIN(0.12) 导致整组弃权（降级从「降质」变「失能」）。
# 这里按 RRF 顺序给递减分：top1 ≥ ABSTAIN_DIRECT(0.5) 走 inject 分支，
# 后续递减但保持 > ABSTAIN_MIN，于是「保 RRF 原序」真正生效。
# 注意不能给全部同分——GAP=0.05 会让同分过不了 inject_top1 分支。
FALLBACK_TOP = 0.50
FALLBACK_STEP = 0.02
FALLBACK_MIN = 0.15   # 略高于 ABSTAIN_MIN(0.12)，保证降级候选不被门槛挡掉


def _get_model():
    global _MODEL
    if _MODEL is None:
        with _LOCK:
            if _MODEL is None:
                import torch
                from sentence_transformers import CrossEncoder
                # FP16 是显存共存的关键，不能省；automodel_args 是 3.4.1 的参数名。
                _MODEL = CrossEncoder(
                    MODEL_PATH, max_length=512, device='cuda',
                    automodel_args={'torch_dtype': torch.float16},
                )
    return _MODEL


def ready() -> bool:
    return _MODEL is not None


def warm_async() -> None:
    """服务启动时异步预热，避免首轮请求等模型加载。"""
    threading.Thread(target=_get_model, daemon=True,
                     name='reranker-warm').start()


def score_pairs(query: str, texts: list[str]) -> list[float]:
    """返回 0~1 的相关性分数（越高越相关），量纲与 ABSTAIN_* 对齐。"""
    if not texts:
        return []
    raw = _get_model().predict([[query, t] for t in texts], batch_size=16)
    import numpy as np
    out = np.asarray(raw, dtype='float32').reshape(-1)
    # 保险：sentence-transformers 分类模型默认已过 sigmoid，这里只在
    # 出现 logits 量纲（超出 0~1）时补一次，正常不重复施加。
    if out.size and (out.min() < 0 or out.max() > 1):
        out = 1.0 / (1.0 + np.exp(-out))
    return out.tolist()
