#!/usr/bin/env python3
"""Move a quoted reply next to the message it quotes.

A WeChat quote renders as a small grey snippet above the reply, like
「菜阳大王：发生的乱七八糟的事好多」. Read in order it looks like the reply came
out of nowhere, because the original may sit dozens of messages earlier.

This reorders the transcript so each quoted reply follows its target, but only
when the target is within --window messages. A quote of something said hundreds
of messages ago stays where it is: dragging it back would tear a line out of its
own time context, which costs more than the confusion it fixes. Those cases are
listed in the report instead.

Usage:
  python reorder_quotes.py --txt corpus/SUBJ.clean.txt [--dry-run] [--window 20]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

LINE_RE = re.compile(r"^\[(?P<ts>[^\]]*)\]\s*(?P<spk>[^：:]{1,16})\s*[：:]\s*(?P<text>.*)$")
QUOTE_RE = re.compile(r"^(?P<name>[^：:\s]{1,12})\s*[：:]\s*(?P<quoted>.+)$")


@dataclass
class Msg:
    raw: str
    ts: str
    speaker: str
    text: str
    quote_author: str | None = None
    quote_text: str | None = None


def parse(line: str) -> Msg | None:
    m = LINE_RE.match(line.rstrip())
    if not m:
        return None
    msg = Msg(raw=line.rstrip(), ts=m.group("ts").strip(),
              speaker=m.group("spk").strip(), text=m.group("text").strip())
    q = QUOTE_RE.match(msg.text)
    if q:
        msg.quote_author = q.group("name")
        msg.quote_text = q.group("quoted").strip()
    return msg


def detect_nicknames(msgs: list[Msg]) -> dict[str, str]:
    """Map a quoted nickname to the side that owns it.

    In a 1:1 chat each side sees the other's nickname in a quote. A name that
    shows up in *my* messages quoting someone is the other person, and vice
    versa.

    The filter matters more than the counting: forwarded documents contain lines
    like "##第二部分：" and "-外部：" which look like quotes but are section
    headings. Only CJK/latin names of at most 8 characters, seen at least twice,
    are considered, and only the two most frequent survive — a 1:1 chat has
    exactly two nicknames.
    """
    name_ok = re.compile(r"^[\u4e00-\u9fa5A-Za-z][\u4e00-\u9fa5A-Za-z0-9_]{0,7}$")
    freq: dict[tuple[str, str], int] = {}
    for m in msgs:
        if not m.quote_author or not name_ok.match(m.quote_author):
            continue
        key = (m.quote_author, m.speaker)
        freq[key] = freq.get(key, 0) + 1

    totals: dict[str, int] = {}
    for (name, _speaker), n in freq.items():
        totals[name] = totals.get(name, 0) + n
    top = sorted(totals.items(), key=lambda kv: -kv[1])[:2]

    owners: dict[str, str] = {}
    for name, _n in top:
        if totals[name] < 2:
            continue
        sides = {spk: n for (nm, spk), n in freq.items() if nm == name}
        # the side that quotes it most often tells us who owns it
        dominant = max(sides.items(), key=lambda kv: kv[1])[0]
        owners[name] = "对方" if dominant == "我" else "我"
    return owners


def find_target(msgs: list[Msg], i: int, author: str, quoted: str) -> int | None:
    needle = quoted[:10]
    for j in range(i - 1, -1, -1):
        m = msgs[j]
        if m.speaker != author:
            continue
        body = m.text
        if body.startswith(needle) or needle.startswith(body[:10]):
            return j
    return None


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    ap = argparse.ArgumentParser()
    ap.add_argument("--txt", required=True)
    ap.add_argument("--out", default="")
    ap.add_argument("--window", type=int, default=20,
                    help="only reorder when the quoted message is within this many messages")
    ap.add_argument("--my-nick", default="", help="the nickname shown when the other side quotes you")
    ap.add_argument("--target-nick", default="", help="the nickname shown when you quote the other side")
    ap.add_argument("--manifest", default="", help="read myNick/targetNick from work\\manifest.json")
    ap.add_argument("--apply", action="store_true", help="write the reordered txt; without it, dry run")
    ap.add_argument("--dry-run", action="store_true", help="kept as an explicit alias for the default")
    args = ap.parse_args()

    src = Path(args.txt)
    if not src.is_file():
        print(f"not found: {src}", file=sys.stderr)
        return 2

    msgs = [m for m in (parse(x) for x in src.read_text(encoding="utf-8-sig").splitlines() if x.strip()) if m]

    my_nick, target_nick = args.my_nick.strip(), args.target_nick.strip()
    if (not my_nick or not target_nick) and args.manifest:
        mp = Path(args.manifest)
        if mp.is_file():
            try:
                data = json.loads(mp.read_text(encoding="utf-8-sig"))
                my_nick = my_nick or str(data.get("myNick") or "").strip()
                target_nick = target_nick or str(data.get("targetNick") or "").strip()
            except (ValueError, OSError):
                pass

    if my_nick and target_nick:
        # Explicit names beat inference: no forwarded-document heading can be
        # mistaken for a contact, and no frequency threshold can drop a real one.
        owners = {target_nick: "对方", my_nick: "我"}
        print(f"使用指定昵称: 我={my_nick}  对方={target_nick}")
    else:
        owners = detect_nicknames(msgs)
        print("未指定昵称，改用自动识别（可能受转发文档干扰，建议传 --my-nick/--target-nick）")
    print("识别到的昵称归属: " + ", ".join(f"{k} -> {v}" for k, v in owners.items()) if owners else "未发现引用")

    plan: dict[int, list[int]] = {}   # target index -> messages to place after it
    stay: list[tuple[int, str]] = []  # quotes kept in place (with reason)
    moved_idx: set[int] = set()

    for i, m in enumerate(msgs):
        if not m.quote_author or m.quote_author not in owners:
            continue
        if not m.quote_text or len(m.quote_text) < 6:
            stay.append((i, "被引用片段过短，无法可靠匹配"))
            continue
        author = owners[m.quote_author]
        j = find_target(msgs, i, author, m.quote_text or "")
        if j is None:
            stay.append((i, "找不到被引用的原话"))
            continue
        distance = i - j
        if distance > args.window:
            stay.append((i, f"被引用消息在 {distance} 条之前，超过窗口"))
            continue
        plan.setdefault(j, []).append(i)
        moved_idx.add(i)

    ordered: list[str] = []
    for idx, m in enumerate(msgs):
        if idx in moved_idx:
            continue
        ordered.append(m.raw)
        for mv in plan.get(idx, []):
            ordered.append(msgs[mv].raw)

    total_moved = sum(len(v) for v in plan.values())
    print(f"总消息 {len(msgs)}  重排 {total_moved} 条  保留原位 {len(stay)} 条")
    for idx, reason in stay[:8]:
        print(f"  保留 L{idx+1} [{msgs[idx].ts}] {reason}")

    if not args.apply:
        print()
        print("dry run：未写文件。加 --apply 生成重排后的文本。")
        return 0

    out = Path(args.out) if args.out else src.with_name(src.stem + ".ordered.txt")
    out.write_text("\n".join(ordered) + "\n", encoding="utf-8")

    report = out.with_name(out.stem.replace(".ordered", "") + ".reorder-report.md")
    rows = ["| 位置 | 时间 | 被引用 | 处理 |", "|---|---|---|---|"]
    for target, movers in sorted(plan.items()):
        for mv in movers:
            rows.append(f"| L{mv+1} | {msgs[mv].ts} | L{target+1}（间隔 {mv-target} 条） | 已移到被引用消息之后 |")
    for idx, reason in stay:
        rows.append(f"| L{idx+1} | {msgs[idx].ts} | — | 保留原位：{reason} |")
    report.write_text(
        f"# 引用重排报告\n\n- 消息 {len(msgs)} 条，重排 {total_moved} 条，保留 {len(stay)} 条\n"
        f"- 窗口：{args.window} 条\n\n" + "\n".join(rows) + "\n",
        encoding="utf-8",
    )

    print(f"kept : {out}")
    print(f"report: {report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
