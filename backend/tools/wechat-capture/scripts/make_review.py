#!/usr/bin/env python3
"""Build a self-contained review page: screenshots on the left, editable text on
the right, with a download button that gives back the edited .txt.

Edit in the browser, download, overwrite data/corpus/<SUBJ>.txt, then rebuild the
jsonl. The txt stays the single source of truth.
"""
from __future__ import annotations

import argparse
import html
import os
from pathlib import Path

TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>校对 · __TITLE__</title>
<style>
  :root { color-scheme: light; }
  * { box-sizing: border-box; }
  body { margin:0; font-family: "Microsoft YaHei", system-ui, sans-serif; background:#f6f7f9; color:#1e293b; }
  header { position:sticky; top:0; z-index:9; background:#fff; border-bottom:1px solid #e2e8f0;
           padding:10px 16px; display:flex; gap:12px; align-items:center; }
  header h1 { font-size:15px; margin:0; font-weight:600; }
  .meta { color:#64748b; font-size:12px; }
  button { border:1px solid #cbd5e1; background:#fff; border-radius:6px; padding:6px 12px;
           font-size:13px; cursor:pointer; }
  button:hover { background:#f1f5f9; }
  button.primary { background:#2563eb; border-color:#2563eb; color:#fff; }
  main { display:grid; grid-template-columns: 42% 58%; gap:0; height:calc(100vh - 53px); }
  #shots { overflow:auto; padding:12px; border-right:1px solid #e2e8f0; }
  #shots img { width:100%; border:1px solid #e2e8f0; border-radius:6px; margin-bottom:10px; cursor:zoom-in; }
  #shots img.wide { cursor:zoom-out; }
  #pane { display:flex; flex-direction:column; padding:12px; }
  #txt { flex:1; width:100%; border:1px solid #e2e8f0; border-radius:8px; padding:12px;
         font-family: Consolas, "Courier New", monospace; font-size:13px; line-height:1.7;
         resize:none; outline:none; background:#fff; }
  #note { font-size:12px; color:#64748b; padding:6px 2px; }
  .warn { color:#b45309; }
</style></head>
<body>
<header>
  <h1>校对 · __TITLE__</h1>
  <span class="meta" id="who">__WHO__</span>
  <span class="meta" id="stat">__STAT__</span>
  <span style="flex:1"></span>
  <button id="dl" class="primary">下载修改后的 txt</button>
</header>
<main>
  <div id="shots"></div>
  <div id="pane">
    <div id="note" class="warn">改完点右上角下载，覆盖 data/corpus/&lt;SUBJ&gt;.txt，再跑 txt2jsonl.py 重建 jsonl。</div>
    <textarea id="txt" spellcheck="false"></textarea>
  </div>
</main>
<script>
const IMAGES = __IMAGES__;
const REL = __REL__;
const box = document.getElementById('shots');
IMAGES.forEach(function (name) {
  const img = document.createElement('img');
  img.src = REL + '/' + name;
  img.loading = 'lazy';
  img.alt = name;
  img.title = name;
  img.onclick = function () { img.classList.toggle('wide'); };
  box.appendChild(img);
});
const ta = document.getElementById('txt');
let dirty = false;
ta.addEventListener('input', function () { dirty = true; refresh(); });
function refresh() {
  const lines = ta.value.split('\\n').filter(function (l) { return l.trim() !== ''; });
  const bad = lines.filter(function (l) { return !/^\\[[^\\]]*\\]\\s*[^：:]{1,16}\\s*[：:]/.test(l); }).length;
  document.getElementById('stat').textContent =
    lines.length + ' 行' + (bad ? ' · ' + bad + ' 行格式待修' : ' · 格式正常') + (dirty ? ' · 已修改' : '');
}
document.getElementById('dl').onclick = function () {
  // strip the display-only nickname suffix before saving; only the label right
  // after the timestamp is touched, never the same words inside a message
  const clean = ta.value.split('\\n').map(function (l) {
    return l.replace(/^(\\[[^\\]]*\\]\\s*)(我|对方)（[^）]*）/, '$1$2');
  }).join('\\n');
  const blob = new Blob([clean], { type: 'text/plain;charset=utf-8' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = '__TXTNAME__';
  document.body.appendChild(a);   // some browsers ignore click() on a detached node
  a.click();
  setTimeout(function () { a.remove(); URL.revokeObjectURL(a.href); }, 1000);
  dirty = false;
  refresh();
};
window.addEventListener('beforeunload', function (e) {
  if (dirty) { e.preventDefault(); e.returnValue = ''; }
});
refresh();
</script>
</body></html>
"""


def main() -> int:
    ap = argparse.ArgumentParser(description="Generate an editable review page.")
    ap.add_argument("--txt", required=True, help="source txt to review/edit")
    ap.add_argument("--shots", required=True, help="folder with the screenshots")
    ap.add_argument("--out", required=True, help="output .html path")
    ap.add_argument("--my-nick", default="", help="shown after 我 in the page (stripped on download)")
    ap.add_argument("--target-nick", default="", help="shown after 对方 in the page (stripped on download)")
    args = ap.parse_args()

    txt_path = Path(args.txt)
    if not txt_path.is_file():
        raise SystemExit(f"txt not found: {txt_path}")

    shots_dir = Path(args.shots)
    images = sorted(p.name for p in shots_dir.glob("*.png"))
    rel = os.path.relpath(shots_dir.resolve(), Path(args.out).resolve().parent).replace("\\", "/")

    who_parts = []
    if args.my_nick.strip():
        who_parts.append(f"我 = {args.my_nick.strip()}")
    if args.target_nick.strip():
        who_parts.append(f"对方 = {args.target_nick.strip()}")
    who = " · ".join(who_parts)

    body = txt_path.read_text(encoding="utf-8-sig")

    # Show who is who while reviewing; the download handler strips the suffix so
    # the saved corpus keeps the plain 我/对方 labels the pipeline expects.
    if args.my_nick.strip():
        body = body.replace("] 我：", f"] 我（{args.my_nick.strip()}）：")
    if args.target_nick.strip():
        body = body.replace("] 对方：", f"] 对方（{args.target_nick.strip()}）：")

    page = (
        TEMPLATE.replace("__TITLE__", html.escape(txt_path.stem))
        .replace("__IMAGES__", "[\n  " + ",\n  ".join(f'"{n}"' for n in images) + "\n]")
        .replace("__REL__", rel)
        .replace("__TXTNAME__", txt_path.name)
        .replace("__STAT__", f"{len(body.splitlines())} 行 · {len(images)} 张截图")
        .replace("__WHO__", who)
        .replace("__BODY__", "")
    )

    # inject the text safely as the textarea default value
    escaped = html.escape(body)
    page = page.replace("<textarea id=\"txt\" spellcheck=\"false\"></textarea>",
                        f"<textarea id=\"txt\" spellcheck=\"false\">{escaped}</textarea>")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page, encoding="utf-8")
    print(f"OK  {out}  ({len(images)} screenshots, {len(body.splitlines())} lines)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
