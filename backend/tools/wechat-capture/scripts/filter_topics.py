#!/usr/bin/env python3
"""Drop work/study conversation segments before persona distillation.

Why segment-level
-----------------
Removing single messages breaks the turn structure: drop "明天开会" and keep
"好的", and what remains is a half-dialogue that teaches the model worse habits
than the work talk did. Messages arrive in bursts, so the unit of judgement is a
burst: consecutive messages with no gap longer than --gap-minutes.

Why it never deletes silently
-----------------------------
Every dropped segment is written to <name>.dropped.txt with its score and the
terms that matched, and the report lists them. You review the discarded half
before trusting the kept half.

Scoring is deliberately transparent (weighted keyword hits per segment) rather
than an opaque model call: you can tune the word list and re-run in seconds.

Usage:
  python filter_topics.py --txt corpus/SUBJ.txt [--apply] [--threshold 4]
                          [--gap-minutes 30] [--report out.md]
"""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

LINE_RE = re.compile(r"^\[(?P<ts>[^\]]*)\]\s*(?P<spk>[^：:]{1,16})\s*[：:]\s*(?P<text>.*)$")

# weight 3 = unmistakably work/study; weight 1 = often appears in those topics
STRONG = [
    "面试", "简历", "offer", "实习", "转正", "试用期", "加班", "开会", "会议", "汇报",
    "项目", "客户", "方案", "合同", "工资", "薪水", "绩效", "kpi", "okr", "老板",
    "领导", "同事", "公司", "出差", "团建", "打卡", "周报", "月报", "需求", "排期",
    "毕设", "论文", "答辩", "导师", "开题", "文献", "实验", "作业", "考试", "复习",
    "课程", "上课", "自习", "成绩", "挂科", "绩点", "保研", "考研", "期末", "期中",
    "答辩", "查重", "专业课", "题库", "刷题",
]
WEAK = [
    "上班", "下班", "工作", "学习", "学校", "老师", "同学", "报告", "材料", "整理",
    "文档", "表格", "数据", "总结", "计划", "任务", "流程", "审批", "报销", "工位",
    "教学楼", "图书馆", "实验室", "课题组", "答辩会", "导师组",
]

STRONG_RE = [(w, re.compile(re.escape(w), re.IGNORECASE)) for w in STRONG]
WEAK_RE = [(w, re.compile(re.escape(w), re.IGNORECASE)) for w in WEAK]


@dataclass
class Line:
    raw: str
    ts: str
    ts_dt: datetime | None
    speaker: str
    text: str


@dataclass
class Segment:
    lines: list[Line] = field(default_factory=list)
    score: int = 0
    hits: list[str] = field(default_factory=list)

    @property
    def first_ts(self) -> str:
        return self.lines[0].ts if self.lines else "--:--"

    @property
    def last_ts(self) -> str:
        return self.lines[-1].ts if self.lines else "--:--"

    @property
    def messages(self) -> list[Line]:
        return [l for l in self.lines if l.speaker not in ("系统",)]


def parse_line(raw: str) -> Line | None:
    m = LINE_RE.match(raw.rstrip())
    if not m:
        return None
    ts = m.group("ts").strip()
    dt = None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(ts, fmt)
            break
        except ValueError:
            continue
    return Line(raw=raw.rstrip(), ts=ts, ts_dt=dt, speaker=m.group("spk").strip(), text=m.group("text").strip())


def score_segment(seg: Segment) -> None:
    hits: list[str] = []
    score = 0
    for line in seg.messages:
        text = line.text
        for word, rx in STRONG_RE:
            if rx.search(text):
                score += 3
                hits.append(word)
        for word, rx in WEAK_RE:
            if rx.search(text):
                score += 1
                hits.append(word)
    # de-duplicate the report list but keep the score per occurrence
    seen = []
    for h in hits:
        if h not in seen:
            seen.append(h)
    seg.score = score
    seg.hits = seen


def split_segments(lines: list[Line], gap_minutes: int) -> list[Segment]:
    segments: list[Segment] = []
    current = Segment()
    prev_dt = None
    for line in lines:
        if prev_dt is not None and line.ts_dt is not None:
            if (line.ts_dt - prev_dt).total_seconds() > gap_minutes * 60:
                segments.append(current)
                current = Segment()
        current.lines.append(line)
        if line.ts_dt is not None:
            prev_dt = line.ts_dt
    if current.lines:
        segments.append(current)
    return segments


def run_window_mode(lines: list[Line], args, src: Path) -> int:
    """Slide a window over the messages and drop only dense runs.

    A segment can be five hours long and contain both a job interview and a
    heart-to-heart; deleting the segment loses the second half. Scoring each
    message, then looking at its neighbourhood, keeps the emotional stretches
    inside a mixed conversation and only removes where work talk comes in runs.
    """
    scores: list[int] = []
    hits_all: list[list[str]] = []
    for line in lines:
        if line.speaker == "系统":
            scores.append(0)
            hits_all.append([])
            continue
        s, hits = 0, []
        for word, rx in STRONG_RE:
            if rx.search(line.text):
                s += 3
                hits.append(word)
        for word, rx in WEAK_RE:
            if rx.search(line.text):
                s += 1
                hits.append(word)
        scores.append(s)
        hits_all.append(hits)

    half = args.window // 2
    marked = []
    for i in range(len(lines)):
        lo, hi = max(0, i - half), min(len(lines), i + half + 1)
        window = [scores[j] for j in range(lo, hi) if lines[j].speaker != "系统"]
        density = sum(window) / max(1, len(window))
        # A message with no work/study term of its own is never dropped even when
        # it sits inside a work burst: that is how "晚安宝宝" survives a following
        # homework thread, and it also splits the run so the neighbour cannot drag
        # neutral lines down with it.
        marked.append(density >= args.win_threshold and scores[i] > 0)

    # Bridge across short neutral replies ("嗯", "好") so a work thread counts as
    # one run, then trim neutral lines at the edges so neither side is dragged in.
    runs: list[list[int]] = []
    i = 0
    while i < len(lines):
        if not marked[i]:
            i += 1
            continue
        j = i
        while j < len(lines) and marked[j]:
            j += 1
        runs.append([i, j - 1])
        i = j

    merged: list[list[int]] = []
    for r in runs:
        if merged and r[0] - merged[-1][1] - 1 <= args.bridge:
            merged[-1][1] = r[1]
        else:
            merged.append([r[0], r[1]])

    keep_idx, drop_runs = [], []
    dropped_flags = [False] * len(lines)
    for a, b in merged:
        while a < b and scores[a] == 0:
            a += 1
        while b > a and scores[b] == 0:
            b -= 1
        if (b - a + 1) >= args.run_min:
            for k in range(a, b + 1):
                dropped_flags[k] = True
            drop_runs.append(list(range(a, b + 1)))

    keep_idx = [k for k in range(len(lines)) if not dropped_flags[k]]

    # Second pass: a conversation that is overwhelmingly work/study is removed
    # outright. Window runs alone leave the neutral filler around a job-hunting
    # session behind, which reads as context-free noise in the corpus.
    if args.seg_drop_density > 0:
        idx_by_id = {id(l): k for k, l in enumerate(lines)}
        for seg in split_segments(lines, args.gap_minutes):
            score_segment(seg)
            msgs = max(1, len(seg.messages))
            if seg.score >= 6 and seg.score / msgs >= args.seg_drop_density:
                idxs = [idx_by_id[id(l)] for l in seg.lines if id(l) in idx_by_id]
                if len(idxs) >= args.run_min:
                    for k in idxs:
                        dropped_flags[k] = True
                    drop_runs.append(idxs)

    keep_idx = [k for k in range(len(lines)) if not dropped_flags[k]]

    kept = len(keep_idx)
    dropped = sum(1 for f in dropped_flags if f)

    print(f"mode          : window (窗口 {args.window}，局部密度 >= {args.win_threshold}，最短连续 {args.run_min} 条)")
    print(f"messages      : {len(lines)}  (kept {kept} / dropped {dropped})")
    print(f"dropped runs  : {len(drop_runs)}")
    print()
    print("被删除的连续片段（最多 12 段）：")
    for run in drop_runs[:12]:
        seg = Segment(lines=[lines[k] for k in run])
        score_segment(seg)
        print(f"  [{lines[run[0]].ts} ~ {lines[run[-1]].ts}] {len(run)} 条  score={seg.score}  "
              f"命中={'/'.join(seg.hits[:6])}")
        print(f"      {lines[run[0]].text[:60]}")

    if not args.apply:
        print()
        print("以上是 dry run。加 --apply 生成过滤后的文本。")
        return 0

    out = Path(args.out) if args.out else src.with_name(src.stem + ".clean.txt")
    out.write_text("\n".join(lines[k].raw for k in keep_idx) + "\n", encoding="utf-8")

    dropped_path = out.with_name(out.stem.replace(".clean", "") + ".dropped.txt")
    blocks = []
    for run in drop_runs:
        seg = Segment(lines=[lines[k] for k in run])
        score_segment(seg)
        blocks.append(f"### [{lines[run[0]].ts} ~ {lines[run[-1]].ts}] {len(run)} 条 "
                      f"score={seg.score} 命中={'/'.join(seg.hits)}")
        blocks.extend(lines[k].raw for k in run)
        blocks.append("")
    dropped_path.write_text("\n".join(blocks), encoding="utf-8")

    report = out.with_name(out.stem.replace(".clean", "") + ".filter-report.md")
    rows = ["| 时间段 | 条数 | 分数 | 命中词 | 首句 |", "|---|---|---|---|---|"]
    for run in drop_runs:
        seg = Segment(lines=[lines[k] for k in run])
        score_segment(seg)
        head = lines[run[0]].text[:30].replace("|", "\\|")
        rows.append(f"| {lines[run[0]].ts} ~ {lines[run[-1]].ts} | {len(run)} | {seg.score} | "
                    f"{'/'.join(seg.hits[:5])} | {head} |")
    report.write_text(
        f"# 过滤报告（window 模式）\n\n- 原 {len(lines)} 条 → 保留 {kept}，移除 {dropped}\n"
        f"- 窗口 {args.window} / 局部密度 ≥ {args.win_threshold} / 最短连续 {args.run_min} 条\n\n"
        + "\n".join(rows) + "\n",
        encoding="utf-8",
    )

    print()
    print(f"kept    : {out}")
    print(f"dropped : {dropped_path}")
    print(f"report  : {report}")
    return 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    ap = argparse.ArgumentParser()
    ap.add_argument("--txt", required=True)
    ap.add_argument("--out", default="", help="filtered txt (default: <txt stem>.filtered.txt)")
    ap.add_argument("--apply", action="store_true", help="write the filtered txt; without it, dry run")
    ap.add_argument("--mode", choices=["window", "include", "exclude"], default="window",
                    help="window: drop dense work runs only; include/exclude: whole-segment modes")
    ap.add_argument("--window", type=int, default=9, help="window mode: neighbourhood size")
    ap.add_argument("--win-threshold", type=float, default=0.5,
                    help="window mode: local density at or above this counts as work context")
    ap.add_argument("--run-min", type=int, default=3,
                    help="window mode: only runs of at least this many messages are dropped")
    ap.add_argument("--bridge", type=int, default=5,
                    help="window mode: join two work runs separated by at most this many neutral lines")
    ap.add_argument("--seg-drop-density", type=float, default=0.5,
                    help="drop a whole conversation when its score/messages reaches this (0 disables)")
    ap.add_argument("--threshold", type=int, default=6, help="exclude mode: minimum segment score")
    ap.add_argument("--density", type=float, default=0.45,
                    help="exclude mode: drop when score/messages >= this")
    ap.add_argument("--max-density", type=float, default=0.10,
                    help="include mode: keep only when score/messages <= this")
    ap.add_argument("--gap-minutes", type=int, default=15)
    args = ap.parse_args()

    src = Path(args.txt)
    if not src.is_file():
        print(f"not found: {src}", file=sys.stderr)
        return 2

    raw_lines = [l for l in src.read_text(encoding="utf-8-sig").splitlines() if l.strip()]
    lines = [p for p in (parse_line(r) for r in raw_lines) if p is not None]
    if not lines:
        print("no parsable lines", file=sys.stderr)
        return 1

    if args.mode == "window":
        return run_window_mode(lines, args, src)

    segments = split_segments(lines, args.gap_minutes)
    for seg in segments:
        score_segment(seg)

    keep, drop = [], []
    for seg in segments:
        msgs = max(1, len(seg.messages))
        density = seg.score / msgs
        if args.mode == "include":
            is_drop = density > args.max_density
        else:
            is_drop = seg.score >= args.threshold and density >= args.density
        (drop if is_drop else keep).append(seg)

    dropped_msgs = sum(len(s.messages) for s in drop)
    kept_msgs = sum(len(s.messages) for s in keep)

    print(f"segments      : {len(segments)}  (kept {len(keep)} / dropped {len(drop)})")
    print(f"messages      : {len(lines)}  (kept {kept_msgs} / dropped {dropped_msgs})")
    if args.mode == "include":
        print(f"mode          : include (保留密度 <= {args.max_density} 的段落)")
    else:
        print(f"mode          : exclude (删除 score >= {args.threshold} 且密度 >= {args.density} 的段落)")
    print()

    print("样本（被判定为工作/学习的段落，最多 12 段）：")
    for seg in drop[:12]:
        head = seg.messages[0] if seg.messages else seg.lines[0]
        msgs = max(1, len(seg.messages))
        print(f"  [{seg.first_ts} ~ {seg.last_ts}] {len(seg.messages)} 条  score={seg.score}  "
              f"密度={seg.score/msgs:.2f}  命中={'/'.join(seg.hits[:6])}")
        print(f"      {head.text[:60]}")

    if not args.apply:
        borderline = sorted(
            (s for s in keep if s.score / max(1, len(s.messages)) >= 0.25),
            key=lambda s: s.score / max(1, len(s.messages)),
            reverse=True,
        )[:8]
        if borderline:
            print()
            print("边界样本（接近阈值但未删除，调低 --density 就会删）：")
            for seg in borderline:
                msgs = max(1, len(seg.messages))
                print(f"  [{seg.first_ts} ~ {seg.last_ts}] {len(seg.messages)} 条 score={seg.score} "
                      f"密度={seg.score/msgs:.2f} 命中={'/'.join(seg.hits[:5])}")
                print(f"      {(seg.messages[0] if seg.messages else seg.lines[0]).text[:50]}")

        print()
        print("以上是 dry run。确认无误后加 --apply 生成过滤后的文本。")
        return 0

    out = Path(args.out) if args.out else src.with_name(src.stem + ".filtered.txt")
    out.write_text("\n".join(l.raw for seg in keep for l in seg.lines) + "\n", encoding="utf-8")

    dropped_path = out.with_name(out.stem.replace(".filtered", "") + ".dropped.txt")
    blocks = []
    for seg in drop:
        blocks.append(f"### [{seg.first_ts} ~ {seg.last_ts}] score={seg.score} 命中={'/'.join(seg.hits)}")
        blocks.extend(l.raw for l in seg.lines)
        blocks.append("")
    dropped_path.write_text("\n".join(blocks), encoding="utf-8")

    report = out.with_name(out.stem.replace(".filtered", "") + ".filter-report.md")
    rows = ["| 时间段 | 条数 | 分数 | 命中词 | 首句 |", "|---|---|---|---|---|"]
    for seg in drop:
        head = (seg.messages[0] if seg.messages else seg.lines[0]).text[:30].replace("|", "\\|")
        rows.append(f"| {seg.first_ts} ~ {seg.last_ts} | {len(seg.messages)} | {seg.score} | "
                    f"{'/'.join(seg.hits[:5])} | {head} |")
    report.write_text(
        f"# 过滤报告\n\n- 原 {len(lines)} 条 → 保留 {kept_msgs} 条，移除 {dropped_msgs} 条\n"
        f"- 段落：共 {len(segments)}，移除 {len(drop)}\n- 阈值：score >= {args.threshold}\n\n"
        + "\n".join(rows) + "\n",
        encoding="utf-8",
    )

    print()
    print(f"kept    : {out}")
    print(f"dropped : {dropped_path}")
    print(f"report  : {report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
