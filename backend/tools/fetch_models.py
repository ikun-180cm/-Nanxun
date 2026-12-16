"""模型下载器（路线C 首次启动 / 设置页调用）。

用 modelscope 下载 bge 模型；emotion/asr/vits 走 GitHub Release（tar.gz）。
分两档：core（bge-m3 + reranker + emotion）与 full（再加 ASR/VITS）。

用法：
    python tools/fetch_models.py --list
    python tools/fetch_models.py core
    python tools/fetch_models.py full
    python tools/fetch_models.py core --json

设计原则：
- 只补缺失模型，已存在的跳过（递归探测关键文件，兼容多种落盘结构）；
- 单个模型失败不影响其它，最后汇总；
- 不联网时明确报错，不静默卡住。

模型托管：
- bge-m3 / bge-reranker：modelscope 公共模型（有 id，直接下）。
- emotion / asr / vits：体量大且 modelscope 源不稳定，改从项目 GitHub Release
  下载打包好的 tar.gz（可用国内镜像加速）。地址见 GITHUB_RELEASE。
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
MODELS_DIR = BACKEND / 'models'

# GitHub Release 基址。走国内镜像时把 github.com 换成 ghproxy 等加速域名，
# 或用环境变量 NANXUN_MODEL_RELEASE 覆盖。
GITHUB_RELEASE = os.environ.get(
    'NANXUN_MODEL_RELEASE',
    'https://github.com/ikun-180cm/-Nanxun/releases/download/v0.1.0',
)

# id -> (目标目录, 体积估算MB, 是否核心)
# id 为空表示走 GitHub Release（见 GH_ASSET）
CATALOG = {
    'bge-m3': ('BAAI/bge-m3', 'bge-m3', 2200, True),
    'bge-reranker': ('BAAI/bge-reranker-v2-m3', 'bge-reranker-v2-m3', 2200, True),
    'emotion': ('', 'emotion-structbert', 391, True),
    'asr': ('', 'sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17', 1100, False),
    'vits': ('', 'vits-zh-hf-fanchen-C', 132, False),
}

# GitHub Release 资产文件名
GH_ASSET = {
    'emotion': 'emotion-structbert.tar.gz',
    'asr': 'sherpa-onnx-sense-voice.tar.gz',
    'vits': 'vits-zh-hf-fanchen-C.tar.gz',
}

# 判定「已安装」的关键文件：递归查找，任一命中即算装好。
# 兼容 modelscope 不同版本落盘差异（.safetensors / .bin / .onnx）。
PROBE_FILES = {
    'bge-m3': ['model.safetensors', 'pytorch_model.bin'],
    'bge-reranker': ['model.safetensors', 'pytorch_model.bin'],
    'emotion': ['model.safetensors', 'pytorch_model.bin'],
    'asr': ['model.onnx', 'model.int8.onnx'],
    'vits': ['vits-zh-hf-fanchen-C.onnx'],
}


def _find_probe(key: str) -> Path | None:
    """递归查关键文件：先按声明路径找，找不到再全 models 目录兜底。

    modelscope 不同版本落盘差异大（层数、快照名都可能不同），
    兜底时用模型名关键字过滤，避免把 bge-m3 的文件误判给 reranker。"""
    wanted = PROBE_FILES.get(key, [])
    rel = CATALOG[key][1]
    # 候选根目录：声明路径 + 常见嵌套变体
    roots = [MODELS_DIR / rel,
             MODELS_DIR / 'models' / rel,
             MODELS_DIR / 'models' / 'models' / f'BAAI--{rel}']
    for root in roots:
        if not root.is_dir():
            continue
        for name in wanted:
            hit = next(root.rglob(name), None)
            if hit:
                return hit
    # 兜底：全 models 目录按模型名关键字匹配
    kw = {'bge-m3': 'bge-m3', 'bge-reranker': 'bge-reranker',
          'emotion': 'emotion', 'asr': 'sense-voice',
          'vits': 'vits'}.get(key, '')
    if kw and MODELS_DIR.is_dir():
        for name in wanted:
            for hit in MODELS_DIR.rglob(name):
                if kw.lower() in str(hit).lower():
                    return hit
    return None


def status() -> dict:
    out = {}
    for key, (mid, rel, mb, core) in CATALOG.items():
        hit = _find_probe(key)
        out[key] = {
            'id': mid or f'github:{GH_ASSET.get(key, key)}',
            'dir': rel, 'size_mb': mb, 'core': core,
            'installed': hit is not None,
            'probe': str(hit) if hit else None,
        }
    return out


def _download_modelscope(mid: str, dest: Path) -> Path:
    from modelscope import snapshot_download
    from dl_progress import (
        SingleLineCallback, finish, quiet_modelscope_tqdm)
    try:
        # 屏蔽 modelscope 内部硬编码的两处 tqdm（无 disable 开关，
        # 输出被捕获时会逐行刷屏），进度统一由单行 callback 显示
        with quiet_modelscope_tqdm():
            return Path(snapshot_download(
                mid, cache_dir=str(dest),
                progress_callbacks=[SingleLineCallback]))
    finally:
        finish()  # 收尾换行，保证不刷屏


def _download_github(key: str, dest: Path) -> Path:
    """从 GitHub Release 下载并解压 tar.gz（加速域名由 GITHUB_RELEASE 决定）。"""
    import shutil
    import tarfile
    import urllib.request

    asset = GH_ASSET.get(key)
    if not asset:
        raise RuntimeError(f'{key} 未配置 GitHub 资产名')
    url = f'{GITHUB_RELEASE}/{asset}'
    tmp = dest / asset
    print(f'[get] {key} <- {url} (约 {CATALOG[key][2]}MB)')
    with urllib.request.urlopen(url, timeout=60) as resp, open(tmp, 'wb') as fh:
        shutil.copyfileobj(resp, fh)
    with tarfile.open(tmp, 'r:gz') as tf:
        tf.extractall(dest)
    tmp.unlink(missing_ok=True)
    return dest


def download(key: str, *, json_mode: bool = False) -> dict:
    st = status()
    info = st[key]
    if info['installed']:
        res = {'model': key, 'status': 'skip', 'reason': f'已安装（{info["probe"]}）'}
        if not json_mode:
            print(f'[skip] {key} 已存在')
        return res

    dest = MODELS_DIR / info['dir'].split('/')[0]
    dest.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    try:
        if CATALOG[key][0]:
            path = _download_modelscope(CATALOG[key][0], dest)
        else:
            path = _download_github(key, dest)
        res = {'model': key, 'status': 'ok', 'path': str(path),
               'elapsed': round(time.time() - t0, 1)}
        if not json_mode:
            print(f'[ok] {key} -> {path} ({res["elapsed"]}s)')
    except Exception as exc:  # noqa: BLE001
        hint = (f'；可从 {GITHUB_RELEASE}/{GH_ASSET.get(key, key)} '
                f'手动下载并解压到 {dest}') if not CATALOG[key][0] else ''
        res = {'model': key, 'status': 'error',
               'error': f'{type(exc).__name__}: {exc}{hint}'}
        if not json_mode:
            print(f'[err] {key}: {res["error"]}')
    return res


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument('tier', nargs='?', choices=['core', 'full'], default='core')
    ap.add_argument('--list', action='store_true')
    ap.add_argument('--json', action='store_true')
    args = ap.parse_args()

    if args.list:
        print(json.dumps(status(), ensure_ascii=False, indent=2))
        return

    st = status()
    targets = [k for k, v in st.items() if v['core']] if args.tier == 'core' else list(st)
    results = [download(k, json_mode=args.json) for k in targets]
    summary = {
        'tier': args.tier,
        'ok': sum(r['status'] in ('ok', 'skip') for r in results),
        'failed': [r for r in results if r['status'] in ('error', 'unavailable')],
        'results': results,
        'all_ready': all(status()[k]['installed'] for k in targets),
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(f'\n完成：{summary["ok"]}/{len(targets)}，'
              f'核心就绪={summary["all_ready"]}')


if __name__ == '__main__':
    main()
