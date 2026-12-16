# -*- coding: utf-8 -*-
"""量一下本地 OCR 的真实吞吐：预热一次，再按批量测边际耗时。"""
from __future__ import annotations

import glob
import sys
import time

from app.services import screenshot_ocr as s

shots = sorted(glob.glob(r'captured/20261204-103238-1d4f/文杨/screenshots/*.png'))
n = int(sys.argv[1]) if len(sys.argv) > 1 else 20
pick = shots[-n:]
print(f'样本 {len(pick)} 张', flush=True)

t0 = time.time()
ok, note = s.probe_local_engine()
print(f'自检 {time.time() - t0:.1f}s -> {ok}', flush=True)

t1 = time.time()
n_ok = s.local_prefetch([str(p) for p in pick])
dt = time.time() - t1
print(f'预识别 {n_ok}/{len(pick)} 张，用时 {dt:.1f}s，均 {dt / max(1, len(pick)):.2f}s/张', flush=True)

t2 = time.time()
hit = 0
for p in pick:
    raw = s._local_ocr_image(p)
    hit += len(raw)
print(f'逐张取缓存 {len(pick)} 张，用时 {time.time() - t2:.2f}s，共 {hit} 行', flush=True)
