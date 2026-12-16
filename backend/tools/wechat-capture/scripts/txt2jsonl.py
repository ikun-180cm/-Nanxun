#!/usr/bin/env python3
"""txt -> jsonl converter with validation.

The .txt file is the single source of truth: humans edit it, this script rebuilds
the .jsonl. Never hand-edit the jsonl.

Exit codes: 0 ok, 1 validation failed, 2 input missing.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

SPEAKER_ALIASES = {
    "对方": "target",
    "我": "self",
    "系统": "system",
    "target": "target",
    "self": "self",
    "system": "system",
}

LINE_RE = re.compile(r"^\[(?P<ts>[^\]]*)\]\s*(?P<spk>[^：:]{1,16})\s*[：:]\s*(?P<text>.*)$")

TIME_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
)


def infer_type(text: str) -> str:
    if text.startswith("[图片]"):
        return "image"
    if text.startswith("[表情]"):
        return "sticker"
    if text.startswith("[语音"):
        return "voice"
    if text.startswith("[文件"):
        return "file"
    if text.startswith("[链接]"):
        return "link"
    return "text"


def parse_ts(raw: str):
    raw = raw.strip()
    if not raw or raw in ("--:--", "-"):
        return None
    for fmt in TIME_FORMATS:
        try:
            return datetime.strptime(raw, fmt).isoformat()
        except ValueError:
            continue
    return None


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    ap = argparse.ArgumentParser(description="Rebuild jsonl from the edited txt.")
    ap.add_argument("--txt", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    src = Path(args.txt)
    if not src.is_file():
        print(f"ERROR: txt not found: {src}", file=sys.stderr)
        return 2

    errors: list[str] = []
    warnings: list[str] = []
    rows: list[dict] = []
    last_ts = None
    seen: dict[tuple, int] = {}

    # utf-8-sig: Notepad and PowerShell add a BOM; strip it or line 1 never matches
    for lineno, raw in enumerate(src.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw.rstrip()
        if not line.strip():
            continue

        m = LINE_RE.match(line)
        if not m:
            errors.append(f"L{lineno}: 不符合 [时间] 说话人：内容  ->  {line[:50]}")
            continue

        spk_raw = m.group("spk").strip()
        if spk_raw not in SPEAKER_ALIASES:
            errors.append(f"L{lineno}: 未知说话人 {spk_raw!r}（只允许 对方 / 我 / 系统）")
            continue

        text = m.group("text").strip()
        if not text:
            warnings.append(f"L{lineno}: 空内容")

        ts = parse_ts(m.group("ts"))
        if ts is None and m.group("ts").strip() not in ("", "--:--"):
            warnings.append(f"L{lineno}: 时间无法解析 {m.group('ts')!r}，按缺失处理")

        if ts is not None and last_ts is not None and ts < last_ts:
            warnings.append(f"L{lineno}: 时间倒序 {ts} < {last_ts}")
        if ts is not None:
            last_ts = ts

        speaker = SPEAKER_ALIASES[spk_raw]
        key = (ts, speaker, text)
        # placeholders such as [图片] / [表情] / [语音 3"] legitimately repeat:
        # two different photos both read as [图片], so never flag those as duplicates
        if key in seen and not text.startswith("["):
            warnings.append(f"L{lineno}: 与 L{seen[key]} 完全重复")
        elif key not in seen:
            seen[key] = lineno

        rows.append(
            {
                "id": f"m{len(rows) + 1:06d}",
                "ts": ts,
                "speaker": speaker,
                "text": text,
                "type": infer_type(text),
                "src": f"line:{lineno}",
            }
        )

    if errors:
        print(f"FAILED: {len(errors)} 处格式错误，未生成 jsonl", file=sys.stderr)
        for e in errors[:40]:
            print("  " + e, file=sys.stderr)
        if len(errors) > 40:
            print(f"  ... 另有 {len(errors) - 40} 处", file=sys.stderr)
        return 1

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    counts: dict[str, int] = {}
    types: dict[str, int] = {}
    for row in rows:
        counts[row["speaker"]] = counts.get(row["speaker"], 0) + 1
        types[row["type"]] = types.get(row["type"], 0) + 1

    stamped = [r["ts"] for r in rows if r["ts"]]
    print(f"OK  {len(rows)} 条 -> {out}")
    print("  说话人: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    print("  类型  : " + ", ".join(f"{k}={v}" for k, v in sorted(types.items())))
    print(f"  时间  : {len(stamped)}/{len(rows)} 条有时间戳")
    if stamped:
        print(f"  跨度  : {min(stamped)} ~ {max(stamped)}")
    if warnings:
        print(f"  WARN  : {len(warnings)} 条")
        for w in warnings[:15]:
            print("    " + w)
        if len(warnings) > 15:
            print(f"    ... 另有 {len(warnings) - 15} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main())
