#!/usr/bin/env python3
"""Quantify a persona from the exported chat corpus.

Every number here is meant to land in persona.yaml as a measurable feature, so
the persona can later be scored instead of argued about.
"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

EMOJI_RE = re.compile(
    "[" "\U0001F300-\U0001FAFF" "\U00002600-\U000027BF" "\U0001F000-\U0001F2FF" "]+"
)
PUNCT = ["。", "！", "？", "，", "～", "~", "…", "、", "；", "：", "!", "?"]
STOP_CHARS = set("的一了是在不和也都就我你他她它们这那有很会要吧呢吗啊哦嗯哈呀嘛把被给让对说去做个上下来去还又才再")


def load(path: Path):
    rows = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def ngrams(texts, n):
    c = Counter()
    for t in texts:
        clean = re.sub(r"[^\u4e00-\u9fa5]", "", t)
        for i in range(len(clean) - n + 1):
            g = clean[i:i + n]
            if all(ch in STOP_CHARS for ch in g):
                continue
            c[g] += 1
    return c


def main() -> int:
    src = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parent / "data" / "LAOXU.jsonl")
    rows = load(src)
    if not rows:
        print("empty", file=sys.stderr)
        return 1

    for r in rows:
        r["dt"] = datetime.fromisoformat(r["ts"]) if r.get("ts") else None

    tgt = [r for r in rows if r["speaker"] == "target"]
    me = [r for r in rows if r["speaker"] == "self"]

    def stats(msgs):
        lens = [len(m["text"]) for m in msgs]
        lens_sorted = sorted(lens)
        n = len(lens) or 1
        return {
            "count": len(msgs),
            "len_mean": round(sum(lens) / n, 1),
            "len_median": lens_sorted[len(lens) // 2] if lens else 0,
            "len_p90": lens_sorted[int(len(lens) * 0.9)] if lens else 0,
            "short_ratio": round(sum(1 for x in lens if x <= 5) / n, 3),
            "long_ratio": round(sum(1 for x in lens if x >= 30) / n, 3),
        }

    out = {"target": stats(tgt), "self": stats(me)}

    # punctuation habits
    def punct_profile(msgs):
        total = len(msgs) or 1
        prof = {}
        for p in PUNCT:
            hits = sum(1 for m in msgs if p in m["text"])
            if hits:
                prof[p] = round(hits / total, 3)
        return prof

    out["target"]["punct"] = punct_profile(tgt)
    out["self"]["punct"] = punct_profile(me)

    # emoji
    for key, msgs in (("target", tgt), ("self", me)):
        c = Counter()
        for m in msgs:
            for e in EMOJI_RE.findall(m["text"]):
                c[e] += 1
        out[key]["emoji_top"] = c.most_common(6)
        out[key]["emoji_msgs"] = sum(1 for m in msgs if EMOJI_RE.search(m["text"]))

    # questions
    for key, msgs in (("target", tgt), ("self", me)):
        q = sum(1 for m in msgs if re.search(r"[?？]|吗|呢$|吧$", m["text"]))
        out[key]["question_ratio"] = round(q / (len(msgs) or 1), 3)

    out["target"]["top2"] = ngrams([m["text"] for m in tgt], 2).most_common(25)
    out["target"]["top3"] = ngrams([m["text"] for m in tgt], 3).most_common(15)

    # hour histogram
    hours = Counter(m["dt"].hour for m in tgt if m["dt"])
    out["target"]["hours"] = sorted(hours.items())
    out["target"]["peak_hours"] = [h for h, c in hours.most_common(4)]

    # reply latency: target replying to self
    gaps = []
    for i in range(1, len(rows)):
        a, b = rows[i - 1], rows[i]
        if a["speaker"] == "self" and b["speaker"] == "target" and a["dt"] and b["dt"]:
            d = (b["dt"] - a["dt"]).total_seconds()
            if 0 <= d <= 86400:
                gaps.append(d)
    gaps.sort()
    if gaps:
        out["target"]["reply_median_s"] = int(gaps[len(gaps) // 2])
        out["target"]["reply_p25_s"] = int(gaps[len(gaps) // 4])
        out["target"]["reply_p75_s"] = int(gaps[int(len(gaps) * 0.75)])

    # burst: consecutive target messages within 90s
    burst = 0
    for i in range(1, len(tgt)):
        if tgt[i]["dt"] and tgt[i - 1]["dt"]:
            if (tgt[i]["dt"] - tgt[i - 1]["dt"]).total_seconds() <= 90:
                burst += 1
    out["target"]["burst_rate"] = round(burst / max(1, len(tgt) - 1), 3)

    # common short openers / endings
    out["target"]["short_msgs"] = [m["text"] for m in tgt if len(m["text"]) <= 4][:20]

    dst = src.with_name("persona-data.json")
    dst.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    print(json.dumps({k: v for k, v in out.items() if k != "target" or True}, ensure_ascii=False, indent=2)[:2500])
    print("\nwritten:", dst)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
