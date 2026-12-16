#!/usr/bin/env python3
"""Merge per-screenshot OCR text into one continuous transcript.

Screens are captured newest-first (0001.png = latest screen, NNNN.png = oldest).
Because we scroll UP, each shot's top overlaps the previous (older) shot's bottom.
Merging therefore walks the files in REVERSE filename order and drops the
overlapping head of each newer shot, so every message lands exactly once.

Input line prefixes (written by the OCR step): TS: / L: / R: / U:
Output: raw transcript with [time] speaker：text, plus conflicts.log.

Exit codes: 0 ok, 1 nothing merged.
"""
from __future__ import annotations

import argparse
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

PREFIX_RE = re.compile(r"^\s*(TS|L|R|U|S)\s*[:：]\s*(.*)$")
NAME_RE = re.compile(r"^(\d+)\.txt$", re.IGNORECASE)
SPEAKER = {"L": "对方", "R": "我", "U": "?", "S": "系统"}
WEEKDAYS = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}


def resolve_ts(raw: str, base: datetime) -> str | None:
    """Turn WeChat's relative separators into a full timestamp.

    WeChat writes '星期四 17:28', '昨天 21:14', '4月5日 21:14' or a full date.
    A captured transcript with only relative stamps cannot be ordered or joined
    against anything else, so anchor them on the capture date.
    """
    s = raw.strip().replace("：", ":")

    m = re.match(r"(\d{4})[年/-](\d{1,2})[月/-](\d{1,2})日?\s*(\d{1,2}):(\d{2})", s)
    if m:
        y, mo, d, hh, mi = (int(x) for x in m.groups())
        try:
            return datetime(y, mo, d, hh, mi).isoformat(sep=" ", timespec="minutes")
        except ValueError:
            return None

    m = re.match(r"(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})", s)
    if m:
        mo, d, hh, mi = (int(x) for x in m.groups())
        for year in (base.year, base.year - 1):
            try:
                cand = datetime(year, mo, d, hh, mi)
            except ValueError:
                return None
            if cand <= base:
                return cand.isoformat(sep=" ", timespec="minutes")
        return None

    m = re.match(r"(今天|昨天|前天)\s*(\d{1,2}):(\d{2})", s)
    if m:
        delta = {"今天": 0, "昨天": 1, "前天": 2}[m.group(1)]
        d0 = base - timedelta(days=delta)
        return d0.replace(hour=int(m.group(2)), minute=int(m.group(3)), second=0, microsecond=0).isoformat(sep=" ", timespec="minutes")

    m = re.match(r"(?:星期|周)([一二三四五六日天])\s*(\d{1,2}):(\d{2})", s)
    if m:
        back = (base.weekday() - WEEKDAYS[m.group(1)]) % 7
        cand = (base - timedelta(days=back)).replace(
            hour=int(m.group(2)), minute=int(m.group(3)), second=0, microsecond=0
        )
        if cand > base:
            cand -= timedelta(days=7)
        return cand.isoformat(sep=" ", timespec="minutes")

    return None


def normalize(text: str) -> str:
    """Compare on content only: ignore spacing and common OCR punctuation drift."""
    return re.sub(r"[\s\u3000]+", "", text)


_NOISE = re.compile(
    r"^[\[【(（]?\s*(表情|动画表情|语音|图片|视频|文件|位置|链接|红包|转账|"
    r"聊天记录|微信红包|语音通话|视频通话|音乐|小程序)\s*[\]】)）]?$"
)
_SYS = re.compile(
    r"撤回了一条消息|拍了拍我|以下为新消息|对方正在输入|消息已发出|"
    r"^发送$|^聊天信息$|^搜索$|^按住\s*说话$"
)


def clean_text(text: str) -> str:
    """Drop UI noise / sticker placeholders and repair OCR-split Chinese spacing."""
    s = (text or "").replace("\u200b", "").strip()
    if not s:
        return ""
    s = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    if not s or _NOISE.match(s) or _SYS.search(s):
        return ""
    if not re.search(r"[\u4e00-\u9fffA-Za-z0-9]", s):
        return ""
    return s


def read_shot(path: Path) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line:
            continue
        m = PREFIX_RE.match(line)
        if m:
            kind, text = m.group(1), m.group(2).strip()
        else:
            kind, text = "U", line
        if kind == "TS" and not text:
            continue
        if kind != "TS" and not text:
            continue
        items.append((kind, text))
    return items


def overlap_len(prev: list[tuple[str, str]], cur: list[tuple[str, str]], cap: int) -> int:
    """Longest k where prev's tail equals cur's head (same kind + same text)."""
    limit = min(cap, len(prev), len(cur))
    for k in range(limit, 0, -1):
        a = [(p[0], normalize(p[1])) for p in prev[-k:]]
        b = [(p[0], normalize(p[1])) for p in cur[:k]]
        if a == b:
            return k
    return 0


def partial_head(prev: list[tuple[str, str]], cur: list[tuple[str, str]]) -> bool:
    """A message cut by the viewport: cur's first line is the tail of prev's last."""
    if not prev or not cur:
        return False
    if prev[-1][0] != cur[0][0] or prev[-1][0] == "TS":
        return False
    full, part = normalize(prev[-1][1]), normalize(cur[0][1])
    return len(part) >= 4 and full.endswith(part)


def partial_tail(prev: list[tuple[str, str]], cur: list[tuple[str, str]]) -> bool:
    """prev's last line was cut at the viewport bottom; cur carries the full line."""
    if not prev or not cur:
        return False
    if prev[-1][0] != cur[0][0] or prev[-1][0] == "TS":
        return False
    part, full = normalize(prev[-1][1]), normalize(cur[0][1])
    return len(part) >= 4 and full.startswith(part)


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    ap = argparse.ArgumentParser(description="Merge per-shot OCR text, de-duplicating overlaps.")
    ap.add_argument("--ocr-dir", required=True, help="folder holding 0001.txt ... NNNN.txt")
    ap.add_argument("--out", required=True, help="output raw transcript (.txt)")
    ap.add_argument("--max-overlap", type=int, default=20)
    ap.add_argument("--base-date", default="", help="YYYY-MM-DD; anchors relative time separators (default: today)")
    args = ap.parse_args()

    if args.base_date:
        base = datetime.strptime(args.base_date, "%Y-%m-%d")
    else:
        base = datetime.now().replace(hour=23, minute=59, second=0, microsecond=0)

    ocr_dir = Path(args.ocr_dir)
    files: list[tuple[int, Path]] = []
    for p in ocr_dir.glob("*.txt"):
        m = NAME_RE.match(p.name)
        if m:
            files.append((int(m.group(1)), p))
    files.sort(key=lambda x: x[0], reverse=True)  # oldest screen first

    if not files:
        print(f"ERROR: 在 {ocr_dir} 里没找到 0001.txt 这类文件", file=sys.stderr)
        return 1

    merged: list[tuple[str, str]] = []
    conflicts: list[str] = []
    dropped = 0

    for idx, path in files:
        cur = read_shot(path)
        if not cur:
            conflicts.append(f"{path.name}: 空文件，已跳过")
            continue

        if not merged:
            merged = list(cur)
            continue

        k = overlap_len(merged, cur, args.max_overlap)
        if k:
            merged.extend(cur[k:])
            dropped += k
            continue

        if partial_head(merged, cur):
            merged.extend(cur[1:])
            dropped += 1
            conflicts.append(f"{path.name}: 首行是上一条的尾部残片，已丢弃")
            continue

        # A screen can start mid-message: a short orphan line that belongs to a
        # message that already sits further up in the merged list. Drop it and
        # retry the overlap instead of duplicating the whole screen.
        skipped = 0
        for drop in (1, 2):
            if len(cur) <= drop:
                break
            k2 = overlap_len(merged, cur[drop:], args.max_overlap)
            if k2:
                merged.extend(cur[drop + k2:])
                dropped += drop + k2
                skipped = drop
                conflicts.append(f"{path.name}: 顶部 {drop} 行为换行残片，已丢弃")
                break
        if skipped:
            continue

        if partial_tail(merged, cur):
            merged.pop()
            merged.extend(cur)
            conflicts.append(f"{path.name}: 上一屏末行被截断，已用本屏完整版本替换")
            continue

        merged.extend(cur)
        conflicts.append(f"{path.name}: 未找到与上一屏的重叠 —— 可能漏屏或截图顺序错")

    # ---- render with time propagation ----
    current_ts: str | None = None
    current_raw: str | None = None
    lines: list[str] = []
    unknown = 0
    unresolved = 0
    for kind, text in merged:
        if kind == "TS":
            current_raw = text.strip()
            current_ts = resolve_ts(current_raw, base)
            if current_ts is None:
                unresolved += 1
                current_ts = current_raw
            continue
        speaker = SPEAKER.get(kind, "?")
        text = clean_text(text)
        if not text:
            continue
        if speaker == "?":
            unknown += 1
        stamp = current_ts if current_ts else "--:--"
        lines.append(f"[{stamp}] {speaker}：{text}")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")

    log = out.with_name("conflicts.log")
    log.write_text("\n".join(conflicts) + ("\n" if conflicts else ""), encoding="utf-8")

    print(f"OK  {len(files)} 屏 -> {len(lines)} 条  =>  {out}")
    print(f"  去重丢弃      : {dropped} 行")
    print(f"  未归属(U)     : {unknown} 条（需人工在 review 页确认左右）")
    print(f"  时间未解析    : {unresolved} 个分隔符（原文保留，需人工补全）")
    print(f"  重叠异常      : {len(conflicts)} 处 -> {log.name if conflicts else '无'}")
    if conflicts:
        for c in conflicts[:10]:
            print("    " + c)
    return 0


if __name__ == "__main__":
    sys.exit(main())
