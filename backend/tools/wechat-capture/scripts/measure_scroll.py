#!/usr/bin/env python3
"""Measure the vertical advance between consecutive chat screenshots.

Scrolling up moves older content down the viewport, so a later frame shows the
earlier frame shifted DOWN by a constant pixel amount.

Comparing raw pixels fails on chat screenshots: the background is a large flat
colour, so nearly every candidate shift scores equally well. Instead this builds
a row-wise "ink profile" (mean vertical gradient per row) and cross-correlates
the two profiles — text rows produce sharp peaks, so the true shift wins.

Usage:
  python measure_scroll.py --shots <screenshots dir> [--msg-height 95]
"""
from __future__ import annotations

import argparse
import statistics
import sys
from pathlib import Path

import numpy as np
from PIL import Image


def load_profile(path: Path, width: int = 400, x0: float = 0.18, x1: float = 0.82) -> np.ndarray:
    img = Image.open(path).convert("L")
    w, h = img.size
    nh = max(1, int(h * width / w))
    g = np.asarray(img.resize((width, nh), Image.BILINEAR), dtype=np.float32)
    g = g[:, int(width * x0): int(width * x1)]
    return np.abs(np.diff(g, axis=0)).mean(axis=1)


def best_shift(pa: np.ndarray, pb: np.ndarray, min_shift: int = 6, max_ratio: float = 0.6) -> tuple[int, float]:
    """b is a shifted DOWN by s pixels; return the s with the highest correlation."""
    h = len(pa)
    best_s, best_c = 0, -2.0
    for s in range(min_shift, int(h * max_ratio)):
        a = pa[: h - s]
        b = pb[s:h]
        if a.std() < 1e-6 or b.std() < 1e-6:
            continue
        c = float(np.corrcoef(a, b)[0, 1])
        if c > best_c:
            best_s, best_c = s, c
    return best_s, best_c


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shots", required=True)
    ap.add_argument("--msg-height", type=float, default=95.0, help="average message row height in px")
    args = ap.parse_args()

    files = sorted(Path(args.shots).glob("*.png"))
    if len(files) < 2:
        print("need at least 2 screenshots", file=sys.stderr)
        return 1

    profiles = [load_profile(f) for f in files]
    prof_h = len(profiles[0])
    real_h = Image.open(files[0]).size[1]
    scale = real_h / prof_h

    shifts, scores = [], []
    print(f"{'pair':<20}{'shift(px)':>12}{'corr':>8}")
    for i in range(len(files) - 1):
        s, c = best_shift(profiles[i], profiles[i + 1])
        shifts.append(s * scale)
        scores.append(c)
        print(f"{files[i].name + '->' + files[i+1].name:<20}{s*scale:>12.0f}{c:>8.2f}")

    med = statistics.median(shifts)
    overlap = max(0.0, 1.0 - med / real_h)
    print()
    print(f"frame height         : {real_h:.0f}px")
    print(f"median advance       : {med:.0f}px   ({overlap*100:.0f}% overlap)")
    print(f"median corr          : {statistics.median(scores):.2f}   (>=0.6 is trustworthy)")
    print()
    print(f"at ~{args.msg_height:.0f}px per message row:")
    print(f"  new messages / frame : {med/args.msg_height:.1f}")
    print(f"  overlap messages     : {(real_h-med)/args.msg_height:.1f}   (want >= 3 for safe de-dup)")
    if med > 0:
        print(f"  screens per 1000 msgs: {1000 / max(0.5, med/args.msg_height):.0f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
