#!/usr/bin/env python3
"""리플레이(예상 vs 실제) PDF: python3 nba/review_pdf.py nba/replays/START_END.json [notes.json]"""
import json
import subprocess
import sys
from pathlib import Path

from report import ASSETS, CSS, ROOT, logo

EXTRA = """
.rv td,.rv th{padding:4px 5px;border-bottom:1px solid #e2e8f0;text-align:center;vertical-align:middle;font-size:9px}
.rv td.l{text-align:left}
.W{color:#16a34a;font-weight:800}.L{color:#dc2626;font-weight:800}.P{color:#64748b;font-weight:800}
.e{font-weight:700}.big{background:#fef2f2}
.box{border:1px solid #e2e8f0;border-radius:10px;padding:8px 12px;margin:8px 0}
.box h3{margin:0 0 4px;font-size:11px}
.box ul{margin:2px 0;padding-left:15px}
"""


def f(x):
    return f"{x:+.1f}".replace("-", "−")


def table(rows):
    body = ""
    for o in rows:
        pk, a = o["pick"], o["actual"]
        big = abs(o["err"]["margin_model"]) >= 10
        body += (f'<tr class="{"big" if big else ""}"><td class="l"><div class="mt">{logo(o["away"], 18)}{o["away"]} <span class="at">@</span> {logo(o["home"], 18)}{o["home"]}</div></td>'
                 f'<td>{o["away"]} {o["pred_score"]["away"]}-{o["pred_score"]["home"]} {o["home"]}</td>'
                 f'<td><b>{pk["side"]} {f(pk["line"])}</b></td><td>{pk["p"]*100:.1f}%</td>'
                 f'<td><b>{a["away"]}-{a["home"]}</b></td><td class="{pk["result"]}">{pk["result"]}</td>'
                 f'<td class="e">{f(o["err"]["margin_model"])}</td><td>{f(o["err"]["margin_market"])}</td>'
                 f'<td class="e">{f(o["err"]["total_market"])}</td><td>{"✅" if o["winner_ok"] else "❌"}</td></tr>')
    return ('<table class="rv"><tr><th>경기</th><th>예상 스코어</th><th>모델 픽</th><th>확률</th><th>실제</th><th>픽</th>'
            '<th>점수차 오차<br>(모델)</th><th>점수차 오차<br>(시장)</th><th>총점 오차<br>(시장−실제)</th><th>승자</th></tr>' + body + '</table>')


def main():
    src = Path(sys.argv[1])
    rows = json.loads(src.read_text())
    notes = json.loads(Path(sys.argv[2]).read_text()) if len(sys.argv) > 2 else {}
    days = sorted({o["date"] for o in rows})
    secs = ""
    for d in days:
        r = [o for o in rows if o["date"] == d]
        w = sum(o["pick"]["result"] == "W" for o in r); l = sum(o["pick"]["result"] == "L" for o in r)
        secs += f'<h2>📅 미국 {d[4:6]}/{d[6:]} (KST {notes.get("kst", {}).get(d, "")}) · 픽 {w}-{l}</h2>' + table(r)
    boxes = "".join(f'<div class="box"><h3>{b["title"]}</h3><ul>{"".join(f"<li>{x}</li>" for x in b["items"])}</ul></div>' for b in notes.get("boxes", []))
    css = CSS.replace("FONTDIR", (ASSETS / "fonts").as_uri()) + EXTRA
    kp = "".join(f'<div class="kpi"><label>{k}</label><div>{v}</div></div>' for k, v in notes.get("kpis", {}).items())
    doc = (f'<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8"><style>{css}</style></head><body>'
           f'<div class="hdr"><div><h1>🔍 {notes.get("title", "예상 vs 실제")}</h1><div class="sub">{notes.get("sub", "")}</div></div><div class="kpis">{kp}</div></div>'
           f'{"<div class=lead>" + notes["headline"] + "</div>" if notes.get("headline") else ""}{secs}{boxes}</body></html>')
    out = ROOT / "reports" / f"review_{src.stem}"
    Path(f"{out}.html").write_text(doc)
    subprocess.run(["node", str(ROOT / "topdf.js"), f"{out}.html", f"{out}.pdf"], check=True, cwd="/tmp")
    print(f"{out}.pdf")


if __name__ == "__main__":
    main()
