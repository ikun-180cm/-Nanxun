#!/usr/bin/env python3
"""Batch-OCR WeChat chat screenshots into the TS / L / R / U label format.

Why this exists
---------------
Reading thousands of screenshots one by one is not viable. This runs PaddleOCR's
PP-OCR Chinese models (through the ONNX runtime that RapidOCR packages) over a
whole folder and writes one text file per screenshot, in exactly the format
merge_ocr.py consumes.

Speaker attribution is geometric, not guessed: a line whose horizontal centre is
left of the chat pane's centre belongs to the other person, right of it belongs
to you. That is the same rule a human applies, but it never drifts between
screens — which is what makes de-duplication across screens reliable.

Dark themes (white text on near-black) are handled by retrying with an inverted
image when the first pass scores poorly.

Usage:
  python ocr_batch.py --shots <dir> --out <dir> [--invert auto|on|off]
                      [--center-tol 0.06] [--limit N] [--resume]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps

TIME_PATTERNS = [
    re.compile(r"^\d{4}年\d{1,2}月\d{1,2}日\s*\d{1,2}:\d{2}$"),
    re.compile(r"^\d{1,2}月\d{1,2}日\s*\d{1,2}:\d{2}$"),
    re.compile(r"^(今天|昨天|前天|星期[一二三四五六日天]|周[一二三四五六日天])\s*\d{1,2}:\d{2}$"),
    re.compile(r"^(上午|下午|凌晨|中午|晚上)?\s*\d{1,2}:\d{2}$"),
    re.compile(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}\s*\d{1,2}:\d{2}$"),
]


# A voice bubble shows nothing but its duration ("9"" / "12"", often misread as
# "6 (" or just "4"). The audio is not accessible from a screenshot, so the
# duration text is replaced with a stable [语音] marker.
VOICE_TEXT = re.compile(r"^\d{1,3}\s*[\"'″”’)(（]?\s*$")


def is_time_line(text: str) -> bool:
    # WeChat sometimes renders the separator with a full-width colon or with no
    # space before the time; both must still count as a timestamp anchor.
    t = re.sub(r"\s+", " ", text).replace("：", ":").strip()
    return any(p.match(t) for p in TIME_PATTERNS)


SYSTEM_PATTERNS = [
    re.compile(r"撤回.{0,3}条消息"),
    re.compile(r"拍了拍"),
    re.compile(r"加入了群聊"),
    re.compile(r"以下为新消息"),
]


def is_system_line(text: str) -> bool:
    return any(p.search(text) for p in SYSTEM_PATTERNS)


def to_boxes(result, scale: float):
    boxes = []
    for item in result or []:
        box, text, score = item[0], item[1], item[2]
        xs = [p[0] * scale for p in box]
        ys = [p[1] * scale for p in box]
        boxes.append({
            "x0": min(xs), "x1": max(xs),
            "y0": min(ys), "y1": max(ys),
            "text": str(text).strip(),
            "score": float(score),
        })
    return [b for b in boxes if b["text"]]


def group_lines(boxes, gap: float = 48.0):
    boxes = sorted(boxes, key=lambda b: (b["y0"], b["x0"]))
    lines: list[dict] = []
    for b in boxes:
        placed = False
        for ln in lines:
            top, bot = max(ln["y0"], b["y0"]), min(ln["y1"], b["y1"])
            h = min(ln["y1"] - ln["y0"], b["y1"] - b["y0"])
            if h > 0 and (bot - top) > 0.5 * h:
                near = (b["x0"] - ln["x1"] < gap) or (ln["x0"] - b["x1"] < gap)
                if near:
                    ln["parts"].append(b)
                    ln["x0"] = min(ln["x0"], b["x0"]); ln["x1"] = max(ln["x1"], b["x1"])
                    ln["y0"] = min(ln["y0"], b["y0"]); ln["y1"] = max(ln["y1"], b["y1"])
                    placed = True
                    break
        if not placed:
            lines.append({"parts": [b], "x0": b["x0"], "x1": b["x1"], "y0": b["y0"], "y1": b["y1"]})
    for ln in lines:
        ln["parts"].sort(key=lambda p: p["x0"])
        ln["text"] = "".join(p["text"] for p in ln["parts"]).strip()
        ln["score"] = sum(p["score"] for p in ln["parts"]) / len(ln["parts"])
    lines.sort(key=lambda l: l["y0"])
    return [l for l in lines if l["text"]]


def line_bg_color(arr, ln):
    """Background colour behind one text line, ignoring the glyph pixels."""
    y0 = int(max(0, ln["y0"] - 4)); y1 = int(min(arr.shape[0], ln["y1"] + 4))
    x0 = int(max(0, ln["x0"] - 8)); x1 = int(min(arr.shape[1], ln["x1"] + 8))
    if y1 <= y0 or x1 <= x0:
        return None
    patch = arr[y0:y1, x0:x1].reshape(-1, 3).astype(int)
    lum = patch.sum(axis=1)
    keep = patch[lum < np.percentile(lum, 60)]  # drop the bright glyphs
    if len(keep) == 0:
        return None
    return keep.mean(axis=0)


def classify(lines, width: int, tol: float, arr=None):
    out = []
    center = width / 2.0
    for ln in lines:
        cx = (ln["x0"] + ln["x1"]) / 2.0
        if is_time_line(ln["text"]) and abs(cx - center) < width * 0.18:
            out.append(("TS", ln["text"], ln["score"]))
            continue

        # Recall / pat / join notices are centred system text, not messages from
        # either side; a geometry guess would attribute them to a person.
        if is_system_line(ln["text"]):
            out.append(("S", ln["text"], ln["score"]))
            continue

        # Bubble colour beats text position: a wrapped line of a right-hand
        # bubble starts left of centre, so geometry alone mislabels it.
        side = None
        if arr is not None:
            bg = line_bg_color(arr, ln)
            if bg is not None:
                r, g, b = bg
                if g - r > 8 and g - b > 4:
                    side = "R"          # WeChat green bubble
                elif abs(g - r) < 8:
                    side = "L"          # neutral grey bubble

        if side is None:
            if cx < center * (1 - tol):
                side = "L"
            elif cx > center * (1 + tol):
                side = "R"
            else:
                side = "U"
        out.append((side, ln["text"], ln["score"]))
    return out


def run_engine(engine, image: Image.Image):
    arr = np.array(image.convert("RGB"))[:, :, ::-1]  # RGB -> BGR
    result, _ = engine(arr)
    return result


def detect_media(arr, text_lines, min_h=60, min_w=80, drop_stickers=False):
    """Find non-text blocks and tell stickers from images.

    WeChat draws an emoji sticker as a sharp-cornered rectangle, while a photo or
    screenshot is clipped into a rounded-corner container. So the four corner
    patches of the block decide it: filled corners mean a sticker (drop it),
    empty corners mean an image (`[图片]`).
    """
    h, w, _ = arr.shape
    gray = arr.mean(axis=2)
    bg = float(np.median(gray))
    mask = np.abs(gray - bg) > 14

    text_rows = np.zeros(h, bool)
    for ln in text_lines:
        y0 = max(0, int(ln["y0"]) - 8)
        y1 = min(h, int(ln["y1"]) + 8)
        text_rows[y0:y1] = True

    row_ink = mask.mean(axis=1)
    blocks = []
    y = 0
    while y < h:
        if row_ink[y] > 0.02 and not text_rows[y]:
            y0 = y
            while y < h and row_ink[y] > 0.02:
                y += 1
            y1 = y
            if y1 - y0 >= min_h:
                cols = np.where(mask[y0:y1].mean(axis=0) > 0.02)[0]
                if len(cols) and int(cols[-1]) - int(cols[0]) >= min_w:
                    blocks.append((int(cols[0]), y0, int(cols[-1]), y1))
        else:
            y += 1

    out = []
    k = 16
    for (x0, y0, x1, y1) in blocks:
        w, h = x1 - x0, y1 - y0
        if h < 80 or w / h > 6:
            continue  # an input bar or a divider, not a media bubble

        def ink(cx, cy):
            patch = mask[max(0, cy):cy + k, max(0, cx):cx + k]
            return float(patch.mean()) if patch.size else 0.0

        corners = [ink(x0, y0), ink(x1 - k, y0), ink(x0, y1 - k), ink(x1 - k, y1 - k)]
        center = ink((x0 + x1) // 2 - k // 2, (y0 + y1) // 2 - k // 2)
        corner_avg = sum(corners) / 4.0
        # Corner rounding is NOT reliable on every theme: in the dark theme the
        # clipped corners render pure black, which still differs from the page
        # background, so a photo's corners look as "filled" as a sticker's.
        # Losing a real photo is worse than labelling a sticker, so unless the
        # caller opts in, every media block is kept as [图片].
        if drop_stickers and center > 0 and corner_avg < 0.7 * center:
            kind = "image"
        elif drop_stickers:
            kind = "sticker"
        else:
            kind = "image"
        out.append({"x0": x0, "y0": y0, "x1": x1, "y1": y1, "kind": kind,
                    "corner": round(corner_avg, 2), "center": round(center, 2)})
    return out


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    ap = argparse.ArgumentParser()
    ap.add_argument("--shots", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--invert", choices=["auto", "on", "off"], default="auto")
    ap.add_argument("--center-tol", type=float, default=0.06)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--resume", action="store_true", help="skip images whose .txt already exists")
    ap.add_argument("--drop-stickers", action="store_true",
                    help="drop square blocks whose corners look filled; unreliable on dark themes")
    args = ap.parse_args()

    shots = Path(args.shots)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    files = sorted(shots.glob("*.png"))
    if args.limit:
        files = files[: args.limit]
    if not files:
        print(f"no PNG in {shots}", file=sys.stderr)
        return 1

    from rapidocr_onnxruntime import RapidOCR

    engine = RapidOCR()
    print(f"engine ready · {len(files)} images · invert={args.invert}")

    summary = []
    started = time.time()
    low = 0

    for i, path in enumerate(files, 1):
        dst = out / (path.stem + ".txt")
        if args.resume and dst.exists():
            continue

        img = Image.open(path)
        width = img.size[0]
        t0 = time.time()

        result = run_engine(engine, img)
        used_invert = False
        scores = [float(r[2]) for r in (result or [])]
        mean = sum(scores) / len(scores) if scores else 0.0

        # dark theme: white-on-black often scores poorly; retry inverted
        if args.invert == "on" or (args.invert == "auto" and mean < 0.62):
            alt = ImageOps.invert(img.convert("RGB"))
            alt_result = run_engine(engine, alt)
            alt_scores = [float(r[2]) for r in (alt_result or [])]
            alt_mean = sum(alt_scores) / len(alt_scores) if alt_scores else 0.0
            if alt_mean > mean + 0.02:
                result, mean, used_invert = alt_result, alt_mean, True

        arr_rgb = np.array(img.convert("RGB"))
        lines = group_lines(to_boxes(result, 1.0))
        rows = classify(lines, width, args.center_tol, arr_rgb)

        # Merge text lines and media blocks into one top-to-bottom sequence.
        # Stickers are dropped: they carry no language and a placeholder would
        # only add noise. Images become [图片] so the turn structure survives.
        entries = []
        for ln, (kind, text, _s) in zip(lines, rows):
            if kind != "TS" and VOICE_TEXT.match(text):
                text = "[语音]"
            entries.append((ln["y0"], kind, text))
        for blk in detect_media(arr_rgb, lines, drop_stickers=args.drop_stickers):
            if blk["kind"] == "sticker":
                continue
            cx = (blk["x0"] + blk["x1"]) / 2
            # Media has no text side to infer from, so split at the midline rather
            # than leaving it unknown; an unattributed [图片] breaks the jsonl build.
            side = "R" if cx > width * 0.5 else "L"
            entries.append((blk["y0"], side, "[图片]"))
        entries.sort(key=lambda e: e[0])

        with dst.open("w", encoding="utf-8") as fh:
            for _y, kind, text in entries:
                fh.write(f"{kind}: {text}\n")

        if mean < 0.55:
            low += 1
        summary.append({
            "file": path.name,
            "lines": len(rows),
            "mean_score": round(mean, 3),
            "inverted": used_invert,
            "seconds": round(time.time() - t0, 2),
        })
        print(f"[{i}/{len(files)}] {path.name}  lines={len(rows)} score={mean:.2f}"
              f"{' (inverted)' if used_invert else ''}  {time.time()-t0:.1f}s")

    elapsed = time.time() - started
    (out.parent / "ocr_summary.json").write_text(
        json.dumps({"count": len(summary), "low_confidence": low,
                    "seconds": round(elapsed, 1), "items": summary},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print()
    print(f"done: {len(summary)} files in {elapsed/60:.1f} min")
    print(f"low-confidence (<0.55): {low}  -> 检查 ocr_summary.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
