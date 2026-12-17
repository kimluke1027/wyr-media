#!/usr/bin/env python3
"""픽 기록 자동 채점 + 누적 성적.

    python3 nba/grade.py          # 채점 안 된 날짜를 모두 채점하고 누적 성적 출력

픽 파일: nba/picks/YYYYMMDD.json (YYYYMMDD = 미국 날짜)
{
  "date_us": "20261216", "made_kst": "2026-12-17 08:35",
  "picks": [
    {"game": "UTAH@CHI", "type": "spread", "side": "CHI", "line": 0.5, "odds": 1.93, "stars": 2},
    {"game": "GS@IND", "type": "total", "side": "under", "line": 226.5, "odds": 1.91, "stars": 1},
    {"game": "LAL@MIN", "type": "ml", "side": "LAL", "odds": 1.83, "stars": 1}
  ]
}
- game: ESPN 약어 "원정@홈"  - type: spread | total | ml
- spread의 line은 side 팀 기준 (CHI +0.5 → 0.5, BOS -11.5 → -11.5)
- tier: "top" (오늘의 픽 1~2개) | "game" (나머지 경기당 픽). 없으면 top으로 본다
- 스테이크 = stars (★=1u, ★★=2u). 확률 53% 미만 픽은 stars 1로 기록한다.
"""
import json
import sys
import urllib.request
from collections import defaultdict
from pathlib import Path

DIR = Path(__file__).resolve().parent / "picks"
ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates="


def finals(date):
    with urllib.request.urlopen(ESPN + date, timeout=30) as r:
        d = json.load(r)
    out = {}
    for e in d["events"]:
        c = e["competitions"][0]
        t = {x["homeAway"]: x for x in c["competitors"]}
        key = f"{t['away']['team']['abbreviation']}@{t['home']['team']['abbreviation']}"
        out[key] = {"id": e["id"], "final": e["status"]["type"]["completed"],
                    "away": t["away"]["team"]["abbreviation"], "home": t["home"]["team"]["abbreviation"],
                    "as": int(t["away"]["score"] or 0), "hs": int(t["home"]["score"] or 0)}
    return out


def closing_line(game_id):
    """DraftKings 마감 라인 (홈 핸디캡, 총점)"""
    try:
        with urllib.request.urlopen(f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event={game_id}", timeout=30) as r:
            pc = (json.load(r).get("pickcenter") or [{}])[0]
        return pc.get("spread"), pc.get("overUnder")
    except Exception:  # noqa: BLE001
        return None, None


def clv(p, g):
    """내가 잡은 라인이 마감보다 몇 점 유리했나 (+면 이득)"""
    sp, ou = closing_line(g["id"])
    if p["type"] == "spread" and sp is not None:
        close = sp if p["side"] == g["home"] else -sp
        return close, round(p["line"] - close, 1)
    if p["type"] == "total" and ou is not None:
        return ou, round((ou - p["line"]) if p["side"] == "over" else (p["line"] - ou), 1)
    return None, None


def grade_pick(p, g):
    side_score = g["hs"] if p["side"] == g["home"] else g["as"]
    opp_score = g["as"] if p["side"] == g["home"] else g["hs"]
    if p["type"] == "ml":
        diff = side_score - opp_score
    elif p["type"] == "spread":
        diff = side_score + p["line"] - opp_score
    else:
        tot = g["as"] + g["hs"]
        diff = (tot - p["line"]) * (1 if p["side"] == "over" else -1)
    res = "W" if diff > 0 else "L" if diff < 0 else "P"
    stake = p.get("stars", 1)
    profit = stake * (p["odds"] - 1) if res == "W" else -stake if res == "L" else 0
    return res, round(profit, 2), f"{g['away']} {g['as']} - {g['hs']} {g['home']}"


def main():
    files = sorted(DIR.glob("2*.json"))
    for f in files:
        d = json.loads(f.read_text())
        if all("result" in p for p in d["picks"]):
            continue
        res = finals(d["date_us"])
        changed = False
        for p in d["picks"]:
            g = res.get(p["game"])
            if "result" in p or not g or not g["final"]:
                continue
            p["result"], p["profit"], p["score"] = grade_pick(p, g)
            p["close_line"], p["clv"] = clv(p, g)
            changed = True
        if changed:
            f.write_text(json.dumps(d, ensure_ascii=False, indent=1))

    tot = defaultdict(lambda: [0, 0, 0, 0.0, 0.0])  # W L P profit staked
    clvs = []
    for f in files:
        d = json.loads(f.read_text())
        day = [0, 0, 0, 0.0]
        lines = []
        for p in d["picks"]:
            if "result" not in p:
                lines.append(f"   ⏳ {pick_str(p)}")
                continue
            for k in ("all", "tier:" + p.get("tier", "top"), f"★{p.get('stars', 1)}", p["type"]):
                t = tot[k]
                t[{"W": 0, "L": 1, "P": 2}[p["result"]]] += 1
                t[3] += p["profit"]
                t[4] += p.get("stars", 1)
            if p.get("clv") is not None:
                clvs.append(p["clv"])
            day[{"W": 0, "L": 1, "P": 2}[p["result"]]] += 1
            day[3] += p["profit"]
            mark = {"W": "✅", "L": "❌", "P": "➖"}[p["result"]]
            c = f", 마감 {p['close_line']} CLV {p['clv']:+g}" if p.get("clv") is not None else ""
            lines.append(f"   {mark} {pick_str(p)}  → {p['score']} ({p['profit']:+.2f}u{c})")
        print(f"[{d['date_us']}] {day[0]}승 {day[1]}패 {day[2]}무 {day[3]:+.2f}u")
        if "-v" in sys.argv:
            print("\n".join(lines))
    print("\n누적")
    if clvs:
        print(f"  CLV 평균 {sum(clvs) / len(clvs):+.2f}점 (마감보다 유리 {sum(c > 0 for c in clvs)}/{len(clvs)})")
    for k in ["all", "tier:top", "tier:game", "★2", "★1", "spread", "total", "ml"]:
        if k in tot:
            w, l, p, pr, st = tot[k]
            n = w + l
            print(f"  {k:7s} {w}승 {l}패 {p}무  적중 {w / n:.1%}  {pr:+.2f}u  ROI {pr / st:+.1%}" if n else f"  {k}: -")


def pick_str(p):
    if p["type"] == "total":
        s = f"{p['game']} {'오버' if p['side'] == 'over' else '언더'} {p['line']}"
    elif p["type"] == "spread":
        s = f"{p['game']} {p['side']} {p['line']:+g}"
    else:
        s = f"{p['game']} {p['side']} 승"
    tag = "TOP " if p.get("tier", "top") == "top" else ""
    return f"{tag}{s} ({p['odds']}) {'★' * p.get('stars', 1)}"


if __name__ == "__main__":
    main()
