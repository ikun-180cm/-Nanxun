r"""独立 OCR 工作进程（由独立 venv 的 python.exe 启动）。

为什么不在后端进程里 import OCR：
  backend 跑在 anaconda python 上，而 anaconda 自带的 onnxruntime 1.23 在本机
  DLL 初始化就失败；一旦后端进程先沾到它，`torch.onnx` / RapidOCR 都可能把
  整个进程带崩（2026-11-26 的 access violation 就是这么来的）。
  所以 OCR 永远跑在这个独立解释器里，后端只通过 JSON 文件交换结果。

用法：
    python ocr_worker.py --selftest --engine paddle
    python ocr_worker.py --engine paddle <输入.json> <输出.json>

输入：["a.png", "b.png"]（相对当前目录或传入绝对路径均可）
输出：{"a.png": [[[x1,y1],[x2,y2],[x3,y3],[x4,y4]], text, score], ...}

引擎：
  paddle —— PaddleOCR 3.x（PP-OCRv6 medium）。**需要模型权重**：首次运行会尝试从
            BOS/ModelScope 下载；本机这两个域名被墙，必须先手动把模型放进
            `_paddle_home/.paddlex/official_models/`，否则初始化会抛
            “No model source is available”。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def _ensure_writable_home() -> None:
    """Paddle 会往 ~/.cache/paddle 与 ~/.paddlex 写东西，沙箱下会被拒。

    这里把 HOME/USERPROFILE 指到工作区里的 _paddle_home，必须在 import paddle 之前调用。
    """
    here = Path(__file__).resolve()
    root = here.parents[3]            # <proj>
    home = root / '_paddle_home'
    # 2026-12-08：Paddle 运行环境收进 backend/envs，工作区顶层只留三个主文件夹。
    for cand in (here.parents[1] / 'envs' / '_paddle_home',
                 here.parents[2] / 'envs' / '_paddle_home',
                 home):
        if cand.is_dir():
            home = cand
            break
    try:
        home.mkdir(parents=True, exist_ok=True)
    except Exception:                 # noqa: BLE001
        return
    os.environ['USERPROFILE'] = str(home)
    os.environ['HOME'] = str(home)
    os.environ.setdefault('PADDLE_PDX_CACHE_HOME', str(home / '.paddlex'))
    os.environ.setdefault('PADDLEOCR_HOME', str(home / '.paddleocr'))


def _selftest(engine: str) -> int:
    if True:
        _ensure_writable_home()
        import paddle  # noqa: F401
        from paddleocr import PaddleOCR  # noqa: F401
        print(json.dumps({'ok': True, 'engine': 'paddle',
                          'paddle': getattr(paddle, '__version__', '?')}))
        return 0
    import onnxruntime  # noqa: F401
    return 1




def _crop_chat_area(img):
    """裁掉左侧会话栏、顶部标题栏、底部输入区，只留气泡区域。

    比例来自最大化后的实测（2902x1570 窗口）：左裁 0.172、上裁 0.080、
    下裁到 0.80。图不是最大化布局（宽高比 < 1.2）时退回整图，避免裁掉内容。
    """
    from PIL import Image
    w, h = img.size
    if w / max(h, 1) < 1.2:
        return img
    box = (int(w * 0.172), int(h * 0.080), w, int(h * 0.800))
    if box[2] - box[0] < 200 or box[3] - box[1] < 200:
        return img
    return img.crop(box)


def _run_paddle(paths: list[str], out_path: str) -> int:
    _ensure_writable_home()
    # Paddle 默认按物理核开 intra-op 线程；多 worker 并行会互相抢核，
    # 实测单张从 14 s 掉到 27 s。统一压到 6 线程。
    # 注意：paddle 3.x 删掉了 paddle.set_num_threads，只能靠环境变量在 import 前生效。
    _threads = os.environ.get('HEC_OCR_THREADS', '6')
    os.environ.setdefault('OMP_NUM_THREADS', _threads)
    os.environ.setdefault('FLAGS_omp_num_threads', _threads)
    import paddle as _paddle
    if hasattr(_paddle, 'set_num_threads'):     # paddle 2.x 才有，3.x 已移除
        _paddle.set_num_threads(int(_threads))
    from paddleocr import PaddleOCR

    ocr = PaddleOCR(
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_textline_orientation=False,
        lang='ch',
        enable_mkldnn=False,
        # PP-OCRv6 默认按长边 ~4000 做检测，单张 27 s；限制到 736 后 6 s，
        # 检测行数不变（实测 4 张：27.4s/30 行 → 5.8s/30 行）。
        text_recognition_batch_size=8,   # PP-OCRv6 + oneDNN 在 paddle 3.3.1 上会抛
    )
    result: dict[str, list] = {}
    for p in paths:
        rows: list = []
        try:
            from PIL import Image
            import numpy as np
            with Image.open(p) as im:
                im = im.convert('RGB')
                # 采集端已经裁到聊天区，这里不能再裁（实测会切掉 45% 行）；
                # 只做等比缩放：0.75 时 19.8s -> 13s，行数 29/29 不变。
                _scale = float(os.environ.get('HEC_OCR_SCALE', '0.75') or 0.75)
                if 0.3 <= _scale < 1.0:
                    im = im.resize((int(im.size[0] * _scale), int(im.size[1] * _scale)), Image.LANCZOS)
                arr = np.array(im)
            for page in ocr.predict(
                    arr,
                    text_det_limit_side_len=int(os.environ.get('HEC_OCR_DET_SIDE', '1024')),
                    text_det_limit_type='max',
            ) or []:
                data = getattr(page, 'json', None) or {}
                res = data.get('res') or {}
                texts = res.get('rec_texts') or []
                scores = res.get('rec_scores') or []
                polys = res.get('rec_polys') or res.get('dt_polys') or []
                for i, text in enumerate(texts):
                    box = polys[i] if i < len(polys) else []
                    box = [[float(pt[0]), float(pt[1])] for pt in box] if len(box) else []
                    score = float(scores[i]) if i < len(scores) else 0.0
                    rows.append([box, text, score])
        except Exception as exc:  # noqa: BLE001
            rows = [{'error': f'{type(exc).__name__}: {exc}'}]
        result[p] = rows
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(result, f, ensure_ascii=False)
    return 0


def main() -> int:
    args = sys.argv[1:]
    engine = os.environ.get('HEC_OCR_ENGINE', 'paddle').strip().lower()
    if '--engine' in args:
        i = args.index('--engine')
        if i + 1 < len(args):
            engine = args[i + 1].strip().lower()
            del args[i:i + 2]
    if engine not in ('paddle',):
        engine = 'paddle'

    if args and args[0] == '--selftest':
        return _selftest(engine)

    if len(args) != 2:
        print('usage: ocr_worker.py [--engine paddle] <in.json> <out.json>',
              file=sys.stderr)
        return 2

    in_path, out_path = args[0], args[1]
    with open(in_path, 'r', encoding='utf-8-sig') as f:
        paths = json.load(f)

    return _run_paddle(paths, out_path)


if __name__ == '__main__':
    raise SystemExit(main())
