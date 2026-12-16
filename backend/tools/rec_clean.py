"""一次性脚本：用最新清洗规则重写某次采集的校对文本。"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.capture import _clean_chat_text  # noqa: E402

JOB = "20261205-182759-0c69"
p = Path(__file__).resolve().parents[1] / "captured" / JOB / "corpus" / "真善美.txt"
out, dropped = [], 0
for line in p.read_text(encoding="utf-8").splitlines():
    m = re.match(r"^\[(.*?)\]\s*(小艺|真善美)：(.*)$", line)
    if not m:
        out.append(line)
        continue
    ts, who, body = m.groups()
    body2 = _clean_chat_text(body)
    if not body2:
        dropped += 1
        continue
    out.append(f"[{ts}] {who}：{body2}")
p.write_text("\n".join(out) + "\n", encoding="utf-8")
print("lines", len(out), "dropped", dropped)
