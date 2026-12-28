#!/usr/bin/env python3
"""NBA 데일리 브리핑 PDF 생성.

입력
  nba/data/YYYYMMDD.json    collect.py 결과 (배당·결장·모델)
  nba/briefs/YYYYMMDD.json  Claude가 쓰는 분석 (픽 근거, 리스크, 확신도, 🔥 픽, 결장 상태 보정)
  nba/picks/*.json          누적 성적 (어제·누적·CLV)
출력
  nba/reports/YYYYMMDD.pdf  (+ 같은 이름 .html)

사용: python3 nba/report.py [YYYYMMDD]
"""
import html
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / "assets"
DOW = "월화수목금토일"


def esc(s):
    return html.escape(str(s))


def crit_cls(v):
    return "c4" if v >= 4 else "c2" if v >= 2 else "c1" if v >= 1 else "c0"


def logo(abbr, size=34):
    p = ASSETS / "logos" / f"{abbr.lower()}.png"
    return f'<img class="logo" src="{p.as_uri()}" style="width:{size}px;height:{size}px">' if p.exists() else ""


def fmt_line(x):
    x = float(x)
    if x == 0:
        return "0"
    s = f"{x:+.1f}".replace(".0", "")
    return s.replace("-", "−")


# ---------------- 누적 성적 ----------------
def ledger(date):
    files = sorted(p for p in (ROOT / "picks").glob("*.json") if p.stem < date)
    tot = {"W": 0, "L": 0, "P": 0, "u": 0.0}
    top = {"W": 0, "L": 0, "P": 0, "u": 0.0}
    clv = []
    yday = None
    for f in files:
        d = json.loads(f.read_text())
        day = {"W": 0, "L": 0, "P": 0, "u": 0.0, "items": []}
        for p in d["picks"]:
            r = p.get("result")
            if r not in ("W", "L", "P"):
                continue
            for t in [tot, day] + ([top] if p.get("tier", "top") == "top" else []):
                t[r] += 1
                t["u"] += p.get("profit", 0)
            if p.get("clv") is not None:
                clv.append(p["clv"])
            day["items"].append(p)
        if day["items"]:
            yday = (f.stem, day)
    return tot, top, (sum(clv) / len(clv) if clv else None), len([c for c in clv if c > 0]), len(clv), yday


def pick_text(p):
    if p["type"] == "spread":
        return f"{p['side']} {fmt_line(p['line'])}"
    if p["type"] == "total":
        return f"{'오버' if p['side'] == 'over' else '언더'} {p['line']}"
    return f"{p['side']} 승"


# ---------------- 폼 하이라이트 ----------------
PLAYER_RE = re.compile(r"^\s*(.+?) \((\w+)\) 시즌 ([\d.]+)점.*?\| 최근(\d) ([\d.]+)점.*?\|(?:.*?\|)? (.+)$")


def form_highlights(form_text, limit=3):
    out = []
    for ln in (form_text or "").splitlines():
        m = PLAYER_RE.match(ln)
        if not m:
            continue
        name, _pos, season, n, recent, tags = m.groups()
        tags = tags.strip()
        if "🔥" in tags:
            kind = "hot"
        elif "🧊" in tags:
            kind = "cold"
        elif "복귀" in tags:
            kind = "ret"
        else:
            continue
        tag_txt = re.sub(r"🔥 상승세|🧊 하락세", "", tags).strip(" ·")
        out.append((kind, name, f"최근{n} {recent}점 (시즌 {season})", tag_txt))
    order = {"hot": 0, "ret": 1, "cold": 2}
    return sorted(out, key=lambda x: order[x[0]])[:limit]


def team_line(form_text):
    m = re.search(r"득점 ([\d.]+)/([\d.]+), 실점 ([\d.]+)/([\d.]+), 3P% ([\d.]+)/([\d.]+)", form_text or "")
    if not m:
        return ""
    pf, pfs, pa, pas, tp, tps = m.groups()
    return f"최근5 득점 <b>{pf}</b> <i>({pfs})</i> · 실점 <b>{pa}</b> <i>({pas})</i> · 3P% <b>{tp}</b> <i>({tps})</i>"


# ---------------- 렌더 ----------------
def dots(seq):
    return "".join(f'<span class="dot {"w" if c == "승" else "l"}">{c}</span>' for c in seq)


def injuries_html(t, override):
    rows = []
    for i in sorted(t["injuries"], key=lambda x: -x["value"]):
        st = override.get(i["name"], i["status_ko"])
        if i["value"] < 1 or st in ("출전 유력", "출전"):
            continue
        tag = ' <span class="lt">장기</span>' if i["baked_in"] else ""
        pts = i["stats"].get("pts", 0)
        rows.append(f'<div class="inj {crit_cls(i["value"])}"><span class="nm">{esc(i["name"])}</span>'
                    f'<span class="st">{esc(st)}</span>{tag}<span class="pts">{pts:.0f}점</span></div>')
    return "".join(rows) or '<div class="none">주요 결장 없음</div>'


def move_text(g):
    h, a = g["teams"]["home"]["abbr"], g["teams"]["away"]["abbr"]
    m = g["model"]
    parts = []
    ms = m.get("move_spread_home") or 0
    if abs(ms) >= 0.5:
        warn = " ⚠️" if abs(ms) >= 1.5 else ""
        parts.append(f"핸디 {h} {fmt_line(ms)} ({a if ms > 0 else h} 쪽){warn}")
    mt = m.get("move_total") or 0
    if abs(mt) >= 0.5:
        warn = " ⚠️" if abs(mt) >= 1.5 else ""
        parts.append(f"총점 {fmt_line(mt)}{warn}")
    return " · ".join(parts) or "이동 없음"


def stars_html(n, verdict):
    s = "★" * n if n else ""
    return f'<span class="stars">{s}</span><span class="verdict">{esc(verdict)}</span>'


def h2h_html(g):
    """상대전적 바: 시즌별 홈팀 기준 승패 + 경기별 스코어 칩"""
    x = g.get("h2h")
    if not x:
        return ""
    parts = []
    for key, name in (("this", "이번 시즌"), ("last", "지난 시즌")):
        d = x[key]
        if not d["games"]:
            parts.append(f'<span class="hs">{name} <b>맞대결 없음</b></span>')
            continue
        chips = "".join(f'<span class="hc {"w" if r["win"] else "l"}">{r["date"][3:]} @{r["at"]} {r["pf"]}-{r["pa"]}</span>'
                        for r in d["games"])
        parts.append(f'<span class="hs">{name} {x["home"]} <b>{d["w"]}승 {d["l"]}패</b> ({d["avg_margin"]:+})</span>{chips}')
    return f'<div class="h2h"><label>상대전적 ({x["home"]} 기준)</label>{"".join(parts)}</div>'


def game_card(g, b, override, is_top):
    h, a = g["teams"]["home"], g["teams"]["away"]
    bk, m, pk = g.get("books") or {}, g["model"], g["pick"]
    sp = bk.get("spread_main") or []
    tm = bk.get("total_main") or []
    op = bk.get("open") or {}
    time = g["tip_kst"].split()[-1]

    def team(t, side):
        rec = t["records"]
        sub = f'{"원정" if side == "away" else "홈"} {rec.get("road" if side == "away" else "home", "")}'
        pat = t.get("pattern", {})
        return (f'<div class="team {side}">{logo(t["abbr"], 36)}<div class="ti">'
                f'<div class="ab">{t["abbr"]} <span class="rec">{rec.get("total", "")}</span></div>'
                f'<div class="sub">{sub} · L10 {t["l10"].get("w", 0)}-{t["l10"].get("l", 0)} · {"B2B · " if t.get("b2b") else ""}휴식 {t.get("rest_days", "-")}일</div>'
                f'<div class="pat"><b>{esc(pat.get("label", ""))}</b> {dots(pat.get("seq", ""))}</div></div></div>')

    ml = f'{a["abbr"]} <b>{bk.get("ml_away_median", "-")}</b> / {h["abbr"]} <b>{bk.get("ml_home_median", "-")}</b>'
    ml_open = f'오픈 {op.get("ml_away", "-")} / {op.get("ml_home", "-")}' if op else ""
    sp_txt = f'{h["abbr"]} <b>{fmt_line(sp[0])}</b>' if sp else "-"
    sp_odds = f'{h["abbr"]} {sp[1]} / {a["abbr"]} {sp[2]}' if sp else ""
    tm_txt = f'<b>{tm[0]}</b>' if tm else "-"
    tm_odds = f'오버 {tm[1]} / 언더 {tm[2]}' if tm else ""

    flags = "".join(f'<span class="flag">⚠️ {esc(f)}</span>' for f in m.get("flags", []))
    reasons = "".join(f"<li>{r}</li>" for r in b.get("reasons", []))
    risk = f'<div class="risk">⚠️ 리스크 · {b["risk"]}</div>' if b.get("risk") else ""
    weak = pk["p"] < 0.53
    verdict = b.get("verdict", "약함" if weak else "★")
    prob = pk["p"] * 100
    note = f'<div class="gnote">{b["note"]}</div>' if b.get("note") else ""

    def forms(t):
        items = form_highlights(t.get("form_text"))
        li = "".join(f'<div class="fp {k}"><span class="fi">{"🔥" if k == "hot" else "🧊" if k == "cold" else "↩︎"}</span>'
                     f'<b>{esc(n)}</b> {esc(s)}{(" · " + esc(x)) if x else ""}</div>' for k, n, s, x in items)
        return f'<div class="tl">{t["abbr"]} {team_line(t.get("form_text"))}</div>{li}'

    return f'''
<div class="game{' top' if is_top else ''}">
  <div class="ghead">
    {team(a, "away")}
    <div class="mid"><div class="time">{time}</div><div class="at">KST</div>{'<div class="hotb">🔥 PICK</div>' if is_top else ''}</div>
    {team(h, "home")}
  </div>
  <div class="odds">
    <div class="ob"><label>승패 배당</label><div>{ml}</div><small>{ml_open}</small></div>
    <div class="ob"><label>핸디캡 기준점</label><div>{sp_txt}</div><small>{sp_odds}</small></div>
    <div class="ob"><label>언더오버 기준점</label><div>{tm_txt}</div><small>{tm_odds}</small></div>
    <div class="ob mv"><label>라인 이동 (오픈→현재)</label><div class="mvt">{move_text(g)}</div><small>모델 예상 {a["abbr"]} {m["score"]["away"]}-{m["score"]["home"]} {h["abbr"]}</small></div>
  </div>
  {h2h_html(g)}
  <div class="two">
    <div><div class="sec">결장 · {a["abbr"]}</div>{injuries_html(a, override)}</div>
    <div><div class="sec">결장 · {h["abbr"]}</div>{injuries_html(h, override)}</div>
  </div>
  <div class="two form">
    <div>{forms(a)}</div><div>{forms(h)}</div>
  </div>
  <div class="pick{' weak' if weak else ''}">
    <div class="ph">
      <span class="pl">🎯 모델 픽</span>
      <span class="pv">{esc(pk["label"])}</span><span class="po">{pk["odds"]}</span>
      <span class="pbar"><span style="width:{min(100, max(0, (prob - 45) * 10)):.0f}%"></span></span>
      <span class="pp">{prob:.1f}%</span>{stars_html(b.get("stars", 0), verdict)}
    </div>
    {flags and f'<div class="flags">{flags}</div>'}
    {f'<ul>{reasons}</ul>' if reasons else ''}
    {risk}{note}
  </div>
</div>'''


def top_card(g, b, rank):
    h, a, pk = g["teams"]["home"], g["teams"]["away"], g["pick"]
    side = pk["side"]
    reasons = "".join(f"<li>{r}</li>" for r in b.get("reasons", [])[:3])
    return f'''
<div class="tcard">
  <div class="trank">🔥 {rank}</div>
  <div class="tteams">{logo(a["abbr"], 30)}<span>{a["abbr"]}</span><span class="at">@</span>{logo(h["abbr"], 30)}<span>{h["abbr"]}</span><span class="tt">{g["tip_kst"].split()[-1]}</span></div>
  <div class="tpick">{logo(side, 44)}<div><div class="tlabel">{esc(pk["label"])}</div>
     <div class="tmeta">배당 <b>{pk["odds"]}</b> · 확률 <b>{pk["p"]*100:.1f}%</b> · {stars_html(b.get("stars", 0), b.get("verdict", ""))}</div></div></div>
  <ul>{reasons}</ul>
</div>'''


CSS = """
@font-face{font-family:P;src:url(FONTDIR/Pretendard-Regular.woff2);font-weight:400}
@font-face{font-family:P;src:url(FONTDIR/Pretendard-SemiBold.woff2);font-weight:600}
@font-face{font-family:P;src:url(FONTDIR/Pretendard-Bold.woff2);font-weight:700}
@font-face{font-family:P;src:url(FONTDIR/Pretendard-ExtraBold.woff2);font-weight:800}
*{box-sizing:border-box}
body{font-family:P,'Noto Color Emoji',sans-serif;font-size:9.6px;color:#1e293b;margin:0;line-height:1.45}
b{font-weight:700}
.hdr{background:linear-gradient(120deg,#0b1730,#1d3a75);color:#fff;border-radius:12px;padding:14px 18px;display:flex;justify-content:space-between;align-items:center}
.hdr h1{margin:0;font-size:22px;font-weight:800;letter-spacing:-.3px}
.hdr .sub{opacity:.75;font-size:10px;margin-top:2px}
.kpis{display:flex;gap:8px}
.kpi{background:rgba(255,255,255,.1);border-radius:8px;padding:6px 10px;min-width:78px}
.kpi label{display:block;font-size:8px;opacity:.7}
.kpi div{font-size:13px;font-weight:800}
.pos{color:#4ade80}.neg{color:#f87171}
.lead{margin:10px 2px;padding:9px 12px;background:#fff7ed;border-left:4px solid #f97316;border-radius:6px;font-size:10.2px}
h2{font-size:13px;font-weight:800;margin:14px 2px 7px;color:#0b1730}
.tops{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.tcard{border:1.5px solid #fdba74;background:linear-gradient(#fff,#fffaf5);border-radius:12px;padding:10px 12px;position:relative}
.trank{position:absolute;top:8px;right:10px;font-weight:800;color:#ea580c;font-size:12px}
.tteams{display:flex;align-items:center;gap:5px;font-weight:700;color:#475569}
.tteams .at{color:#94a3b8;margin:0 2px}.tteams .tt{margin-left:6px;color:#64748b;font-weight:600}
.tpick{display:flex;align-items:center;gap:10px;margin:8px 0 4px}
.tlabel{font-size:20px;font-weight:800;color:#0b1730}
.tmeta{color:#475569}
.tcard ul{margin:4px 0 0;padding-left:15px}.tcard li{margin:2px 0}
table{width:100%;border-collapse:collapse}
.sched td,.sched th{padding:3px 6px;border-bottom:1px solid #e2e8f0;text-align:left;vertical-align:middle}
th{font-size:8.5px;color:#64748b;font-weight:600;background:#f8fafc}
.mt{display:flex;align-items:center;gap:5px;font-weight:700}
.mt .logo{width:18px;height:18px}
.mt .at{color:#94a3b8;font-weight:400}
.hotrow td{background:#fff7ed}
.game{border:1px solid #e2e8f0;border-radius:12px;padding:8px 11px;margin:0 0 8px;break-inside:avoid;page-break-inside:avoid}
.game.top{border:1.5px solid #fdba74;box-shadow:0 0 0 3px #fff1e6}
.ghead{display:grid;grid-template-columns:1fr 88px 1fr;align-items:center}
.team{display:flex;align-items:center;gap:8px}
.team.home{flex-direction:row-reverse;text-align:right}
.ab{font-size:16px;font-weight:800;color:#0b1730}
.rec{font-size:11px;color:#475569;font-weight:600}
.sub{color:#64748b;font-size:8.6px}
.pat{margin-top:2px;font-size:8.6px}
.dot{display:inline-block;width:13px;height:13px;line-height:13px;border-radius:50%;text-align:center;font-size:7px;color:#fff;margin-left:1.5px;font-weight:700}
.dot.w{background:#16a34a}.dot.l{background:#dc2626}
.mid{text-align:center}
.time{font-size:18px;font-weight:800;color:#0b1730}
.at{font-size:8px;color:#94a3b8}
.hotb{margin-top:2px;display:inline-block;background:#f97316;color:#fff;border-radius:10px;padding:1px 7px;font-size:8px;font-weight:800}
.odds{display:grid;grid-template-columns:1fr 1fr 1fr 1.3fr;gap:6px;margin:6px 0}
.ob{background:#f1f5f9;border-radius:8px;padding:5px 8px}
.ob label{display:block;font-size:7.8px;color:#64748b;font-weight:600}
.ob div{font-size:11px}
.ob b{font-size:12.5px;color:#0b1730}
.ob small{color:#64748b;font-size:8px}
.mvt{font-size:9px!important;font-weight:600}
.h2h{margin:6px 0 4px;font-size:10px;color:#475569;display:flex;flex-wrap:wrap;gap:4px;align-items:center}
.h2h label{font-weight:700;color:#0f172a;margin-right:4px}
.h2h .hs{margin:0 4px 0 6px}
.h2h .hc{padding:1px 5px;border-radius:4px;font-size:9px}
.h2h .hc.w{background:#dcfce7;color:#166534}
.h2h .hc.l{background:#fee2e2;color:#991b1b}
.two{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.sec{font-size:8px;color:#64748b;font-weight:700;margin-bottom:2px;text-transform:uppercase}
.inj{display:flex;align-items:center;gap:5px;padding:1px 6px;margin:1.5px 0;border-radius:5px;border-left:3px solid}
.inj .nm{font-weight:700}.inj .st{color:#475569}.inj .pts{margin-left:auto;color:#64748b}
.inj .lt{font-size:7.5px;background:#e2e8f0;color:#475569;border-radius:4px;padding:0 4px}
.c4{border-color:#dc2626;background:#fef2f2}.c2{border-color:#f97316;background:#fff7ed}.c1{border-color:#eab308;background:#fefce8}.c0{border-color:#cbd5e1}
.none{color:#94a3b8;padding:2px 6px}
.form{margin-top:4px}
.tl{font-size:8.4px;color:#475569;margin-bottom:2px}.tl i{color:#94a3b8;font-style:normal}
.fp{font-size:8.4px;margin:0.5px 0}.fp.hot b{color:#c2410c}.fp .fi{display:inline-block;width:14px}
.fp.cold{color:#0369a1}
.pick{margin-top:6px;background:#eff6ff;border:1px solid #bfdbfe;border-radius:9px;padding:7px 10px}
.pick.weak{background:#f8fafc;border-color:#e2e8f0}
.ph{display:flex;align-items:center;gap:8px}
.pl{font-weight:700;color:#1d4ed8}.weak .pl{color:#475569}
.pv{font-size:15px;font-weight:800;color:#0b1730}
.po{background:#0b1730;color:#fff;border-radius:5px;padding:1px 6px;font-weight:700}
.pbar{flex:0 0 90px;height:7px;background:#e2e8f0;border-radius:4px;overflow:hidden}
.pbar span{display:block;height:100%;background:linear-gradient(90deg,#60a5fa,#1d4ed8)}
.pp{font-weight:800;font-size:12px}
.stars{color:#f59e0b;font-size:12px}
.verdict{color:#64748b;font-size:8.6px}
.flags{margin-top:4px}.flag{display:inline-block;background:#fef3c7;color:#92400e;border-radius:5px;padding:1px 6px;margin-right:4px;font-size:8.3px}
.pick ul{margin:5px 0 0;padding-left:15px}.pick li{margin:1.5px 0}
.risk{margin-top:4px;color:#b91c1c;font-size:9px}
.gnote{margin-top:3px;color:#475569;font-size:8.8px}
.watch{margin:8px 2px;padding:8px 12px;background:#f1f5f9;border-radius:8px}
.legend{color:#64748b;font-size:8.3px;margin:4px 2px}
.pb{break-before:page}
"""


def build(date):
    data = json.loads((ROOT / "data" / f"{date}.json").read_text())
    bp = ROOT / "briefs" / f"{date}.json"
    brief = json.loads(bp.read_text()) if bp.exists() else {}
    override = brief.get("inj_override", {})
    bgames = brief.get("games", {})
    top = brief.get("top") or [g["pick"]["game"] for g in sorted(data["games"], key=lambda g: -g["pick"]["p"])[:2]]
    games = sorted(data["games"], key=lambda g: (g["tip_kst"], g["pick"]["game"]))
    gmap = {g["pick"]["game"]: g for g in games}

    tip = None
    if games:
        y = int(date[:4]); mo = int(games[0]["tip_kst"].split("/")[0])
        tip = datetime.strptime(f"{y + (1 if mo < int(date[4:6]) else 0)}/" + games[0]["tip_kst"].split()[0], "%Y/%m/%d")
    day = f'{tip.month}/{tip.day}({DOW[tip.weekday()]})' if tip else date

    tot, topl, clv, clv_pos, clv_n, yday = ledger(date)
    def u(x):
        return f'<span class="{"pos" if x >= 0 else "neg"}">{x:+.2f}u</span>'
    kpis = ""
    if yday:
        d = yday[1]
        kpis += f'<div class="kpi"><label>어제</label><div>{d["W"]}-{d["L"]} {u(d["u"])}</div></div>'
    kpis += f'<div class="kpi"><label>누적</label><div>{tot["W"]}-{tot["L"]} {u(tot["u"])}</div></div>'
    kpis += f'<div class="kpi"><label>🔥 픽 누적</label><div>{topl["W"]}-{topl["L"]} {u(topl["u"])}</div></div>'
    if clv is not None:
        kpis += f'<div class="kpi"><label>CLV 평균</label><div>{clv:+.2f} <small style="font-size:8px;opacity:.7">({clv_pos}/{clv_n})</small></div></div>'

    yline = ""
    if yday:
        yline = "어제 결과: " + " · ".join(f'{pick_text(p)} {"✅" if p["result"] == "W" else "❌" if p["result"] == "L" else "➖"}' for p in yday[1]["items"])

    tops = "".join(top_card(gmap[k], bgames.get(k, {}), i + 1) for i, k in enumerate(top) if k in gmap)

    sched = ""
    for g in games:
        h, a = g["teams"]["home"], g["teams"]["away"]
        k = g["pick"]["game"]
        sched += (f'<tr class="{"hotrow" if k in top else ""}"><td><b>{g["tip_kst"].split()[-1]}</b></td>'
                  f'<td><div class="mt">{logo(a["abbr"], 18)}{a["abbr"]} <span class="at">@</span> {logo(h["abbr"], 18)}{h["abbr"]}</div></td>'
                  f'<td>{a["records"].get("total")} / {h["records"].get("total")}</td>'
                  f'<td>{a.get("pattern", {}).get("label", "")} / {h.get("pattern", {}).get("label", "")}</td>'
                  f'<td><b>{"🔥 " if k in top else ""}{esc(g["pick"]["label"])}</b> ({g["pick"]["odds"]})</td>'
                  f'<td>{g["pick"]["p"]*100:.1f}%</td><td>{esc(bgames.get(k, {}).get("verdict", "약함" if g["pick"]["p"] < .53 else "★"))}</td></tr>')

    watch = "".join(f"<li>{w}</li>" for w in brief.get("watch", []))
    cards = "".join(game_card(g, bgames.get(g["pick"]["game"], {}), override, g["pick"]["game"] in top) for g in sorted(games, key=lambda g: g["pick"]["game"] not in top))

    css = CSS.replace("FONTDIR", (ASSETS / "fonts").as_uri())
    doc = f'''<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8"><style>{css}</style></head><body>
<div class="hdr"><div><h1>🏀 NBA DAILY · {day}</h1>
<div class="sub">{len(games)}경기 · 데이터 {esc(data.get("generated_kst", ""))} KST · 배당은 소수점(북 중앙값)</div></div>
<div class="kpis">{kpis}</div></div>
{f'<div class="lead">{brief["headline"]}</div>' if brief.get("headline") else ''}
{f'<div class="legend">{yline}</div>' if yline else ''}
<h2>🔥 오늘의 PICKS</h2><div class="tops">{tops}</div>
{f'<div class="watch"><b>팁오프 전 체크</b><ul style="margin:3px 0 0;padding-left:15px">{watch}</ul></div>' if watch else ''}
<h2>📅 일정 & 모델 픽 요약</h2>
<table class="sched"><tr><th>KST</th><th>경기</th><th>전적</th><th>흐름</th><th>모델 픽</th><th>확률</th><th>확신도</th></tr>{sched}</table>
<div class="legend">결장 비중: 🟥 4점+ · 🟧 2~4 · 🟨 1~2 · "장기" = 최근 폼에 이미 반영 · ★ = 53%+, ★★ = 55%+ & 타이밍 엣지 · 언더오버는 늦은 뉴스 없으면 패스</div>
<div class="pb"></div>
<h2>🏀 경기별 분석</h2>
{cards}
</body></html>'''
    out_dir = ROOT / "reports"
    out_dir.mkdir(exist_ok=True)
    hp, pp = out_dir / f"{date}.html", out_dir / f"{date}.pdf"
    hp.write_text(doc)
    subprocess.run(["node", str(ROOT / "topdf.js"), str(hp), str(pp)], check=True, cwd="/tmp")
    print(pp)
    return pp


if __name__ == "__main__":
    if len(sys.argv) > 1:
        d = sys.argv[1]
    else:
        d = max(p.stem for p in (ROOT / "data").glob("2*.json"))
    build(d)
