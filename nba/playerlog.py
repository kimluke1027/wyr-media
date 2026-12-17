#!/usr/bin/env python3
"""선수 경기 기록 축적 + 선수/팀 폼 분석.

    python3 nba/playerlog.py              # 이번 시즌 기록을 어제까지 갱신
    python3 nba/playerlog.py form DAL     # 팀 핵심 선수 폼 출력

저장: nba/db/player_games_<시즌>.csv (커밋해서 세션이 바뀌어도 유지)
한 줄 = 선수 1명의 경기 1개. DNP는 min=0, dnp 사유와 함께 저장한다(결장 이력 추적용).
"""
import csv
import json
import sys
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
ROOT = Path(__file__).resolve().parent
DB = ROOT / "db"
CACHE = ROOT / "data" / "cache"
SEASON = {"year": 2027, "start": "20261020"}   # 2026-27 시즌 (ESPN season.year = 2027)
FIELDS = ["date", "game_id", "team", "opp", "home", "player_id", "name", "pos", "starter",
          "min", "pts", "reb", "oreb", "ast", "stl", "blk", "to", "fgm", "fga", "tpm", "tpa",
          "ftm", "fta", "pm", "dnp"]


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def summary(gid):
    p = CACHE / f"{gid}.json"
    if p.exists():
        d = json.loads(p.read_text())
        if d.get("boxscore", {}).get("players"):
            return d
    d = get(f"{ESPN}/summary?event={gid}")
    CACHE.mkdir(parents=True, exist_ok=True)
    slim = {"pickcenter": d.get("pickcenter"), "boxscore": {"players": d.get("boxscore", {}).get("players", [])}}
    p.write_text(json.dumps(slim))
    return slim


def db_path():
    return DB / f"player_games_{SEASON['year']}.csv"


def load():
    p = db_path()
    if not p.exists():
        return []
    with p.open() as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        for k in FIELDS[9:24]:
            r[k] = float(r[k] or 0)
        r["home"] = r["home"] == "1"
        r["starter"] = r["starter"] == "1"
    return rows


def num(v):
    try:
        return float(str(v).replace("+", ""))
    except (TypeError, ValueError):
        return 0.0


def split(v):
    try:
        a, b = v.split("-")
        return int(a), int(b)
    except (ValueError, AttributeError):
        return 0, 0


def update(end=None):
    end = end or (datetime.now(ZoneInfo("America/New_York")) - timedelta(days=1)).strftime("%Y%m%d")
    have = {r["game_id"] for r in load()}
    d = datetime.strptime(SEASON["start"], "%Y%m%d")
    dates = []
    while d.strftime("%Y%m%d") <= end:
        dates.append(d.strftime("%Y%m%d"))
        d += timedelta(days=1)
    with ThreadPoolExecutor(16) as ex:
        boards = list(ex.map(lambda x: (x, get(f"{ESPN}/scoreboard?dates={x}")["events"]), dates))
    todo = []
    for date, evs in boards:
        for e in evs:
            if (e["status"]["type"]["completed"] and e.get("season", {}).get("type") == 2
                    and e["id"] not in have):
                c = e["competitions"][0]
                t = {x["homeAway"]: x["team"]["abbreviation"] for x in c["competitors"]}
                todo.append((date, e["id"], t))
    with ThreadPoolExecutor(16) as ex:
        sums = list(ex.map(lambda x: (x, summary(x[1])), todo))
    new = []
    for (date, gid, t), s in sums:
        for team in s["boxscore"]["players"]:
            ab = team["team"]["abbreviation"]
            home = ab == t["home"]
            opp = t["away"] if home else t["home"]
            st = team["statistics"][0]
            names = st["names"]
            for a in st["athletes"]:
                v = dict(zip(names, a.get("stats") or []))
                fgm, fga = split(v.get("FG"))
                tpm, tpa = split(v.get("3PT"))
                ftm, fta = split(v.get("FT"))
                mins = num(v.get("MIN"))
                new.append({
                    "date": date, "game_id": gid, "team": ab, "opp": opp, "home": int(home),
                    "player_id": a["athlete"]["id"], "name": a["athlete"]["displayName"],
                    "pos": (a["athlete"].get("position") or {}).get("abbreviation", ""),
                    "starter": int(bool(a.get("starter"))), "min": mins,
                    "pts": num(v.get("PTS")), "reb": num(v.get("REB")), "oreb": num(v.get("OREB")),
                    "ast": num(v.get("AST")), "stl": num(v.get("STL")), "blk": num(v.get("BLK")),
                    "to": num(v.get("TO")), "fgm": fgm, "fga": fga, "tpm": tpm, "tpa": tpa,
                    "ftm": ftm, "fta": fta, "pm": num(v.get("+/-")),
                    "dnp": (a.get("reason") or "DNP") if (a.get("didNotPlay") or mins == 0) else "",
                })
    DB.mkdir(exist_ok=True)
    p = db_path()
    exists = p.exists()
    with p.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if not exists:
            w.writeheader()
        w.writerows(new)
    return len(todo), len(new)


def avg(rows, k):
    return sum(r[k] for r in rows) / len(rows) if rows else 0.0


def pct(rows, m, a):
    att = sum(r[a] for r in rows)
    return sum(r[m] for r in rows) / att * 100 if att else 0.0


def team_form(abbr, rows=None, n=5):
    """팀 핵심 선수 폼 + 팀 최근 n경기 지표"""
    rows = rows if rows is not None else load()
    tr = [r for r in rows if r["team"] == abbr]
    games = sorted({(r["date"], r["game_id"]) for r in tr})
    if not games:
        return None
    gids = [g for _, g in games]
    last = set(gids[-n:])
    byp = defaultdict(list)
    for r in tr:
        byp[r["player_id"]].append(r)
    players = []
    for pid, pr in byp.items():
        pr.sort(key=lambda r: r["date"])
        played = [r for r in pr if r["min"] > 0]
        if len(played) < 3:
            continue
        rec = [r for r in played if r["game_id"] in last]
        # 연속 결장 후 복귀: 직전 출전 경기 사이에 팀 경기를 몇 개 빠졌나
        idx = {g: i for i, g in enumerate(gids)}
        pi = [idx[r["game_id"]] for r in played]
        missed_streak = 0
        games_since_return = None
        for j in range(len(pi) - 1, 0, -1):
            gap = pi[j] - pi[j - 1] - 1
            if gap >= 3:
                missed_streak = gap
                games_since_return = len(pi) - j
                break
        absent_now = len(gids) - 1 - pi[-1]   # 마지막 팀 경기 이후 연속 결장 수
        players.append({
            "name": pr[0]["name"], "pos": pr[0]["pos"], "gp": len(played),
            "min": avg(played, "min"), "pts": avg(played, "pts"), "reb": avg(played, "reb"),
            "ast": avg(played, "ast"), "fg": pct(played, "fgm", "fga"), "tp": pct(played, "tpm", "tpa"),
            "pm": avg(played, "pm"),
            "l_n": len(rec), "l_min": avg(rec, "min"), "l_pts": avg(rec, "pts"), "l_reb": avg(rec, "reb"),
            "l_ast": avg(rec, "ast"), "l_fg": pct(rec, "fgm", "fga"), "l_tp": pct(rec, "tpm", "tpa"),
            "l_tpa": avg(rec, "tpa"), "l_pm": avg(rec, "pm"),
            "last": [(r["date"][4:], int(r["pts"]), int(r["min"])) for r in played[-3:]],
            "returned_after": missed_streak if games_since_return and games_since_return <= 5 else 0,
            "games_since_return": games_since_return if games_since_return and games_since_return <= 5 else None,
            "absent_now": absent_now,
        })
    players.sort(key=lambda p: -p["min"] * p["gp"])
    # 팀 지표 (최근 n경기 vs 시즌)
    def team_stats(gset):
        rs = [r for r in tr if r["game_id"] in gset]
        opp = [r for r in rows if r["game_id"] in gset and r["team"] != abbr]
        ng = len(gset)
        if not ng:
            return {}
        poss = (sum(r["fga"] for r in rs) + 0.44 * sum(r["fta"] for r in rs)
                - sum(r["oreb"] for r in rs) + sum(r["to"] for r in rs)) / ng
        return {"pf": sum(r["pts"] for r in rs) / ng, "pa": sum(r["pts"] for r in opp) / ng,
                "tp": pct(rs, "tpm", "tpa"), "tpa": sum(r["tpa"] for r in rs) / ng,
                "opp_tp": pct(opp, "tpm", "tpa"), "to": sum(r["to"] for r in rs) / ng, "pace": poss}
    return {"players": players[:9], "season": team_stats(set(gids)), "recent": team_stats(last), "n": n}


def form_text(abbr, rows=None):
    f = team_form(abbr, rows)
    if not f:
        return f"{abbr}: 기록 없음"
    s, r = f["season"], f["recent"]
    L = [f"[{abbr}] 팀 최근5 vs 시즌: 득점 {r['pf']:.1f}/{s['pf']:.1f}, 실점 {r['pa']:.1f}/{s['pa']:.1f}, "
         f"3P% {r['tp']:.1f}/{s['tp']:.1f} (시도 {r['tpa']:.1f}/{s['tpa']:.1f}), 상대 3P% {r['opp_tp']:.1f}/{s['opp_tp']:.1f}, "
         f"페이스 {r['pace']:.1f}/{s['pace']:.1f}, 턴오버 {r['to']:.1f}/{s['to']:.1f}"]
    for p in f["players"]:
        tag = []
        if p["absent_now"] >= 1:
            tag.append(f"최근 {p['absent_now']}경기 연속 결장")
        if p["games_since_return"]:
            tag.append(f"{p['returned_after']}경기 결장 후 복귀 {p['games_since_return']}경기째")
        if p["l_n"] >= 3:
            d = p["l_pts"] - p["pts"]
            if d >= 4:
                tag.append("🔥 상승세")
            elif d <= -4:
                tag.append("🧊 하락세")
            if p["l_min"] - p["min"] >= 4:
                tag.append("출전시간↑")
            elif p["l_min"] - p["min"] <= -4:
                tag.append("출전시간↓")
        last = ", ".join(f"{d} {pt}점/{m}분" for d, pt, m in p["last"])
        L.append(f"  {p['name']} ({p['pos']}) 시즌 {p['pts']:.1f}점 {p['reb']:.1f}리 {p['ast']:.1f}어 "
                 f"FG {p['fg']:.0f}% 3P {p['tp']:.0f}% {p['min']:.0f}분 GP{p['gp']} ±{p['pm']:+.1f} | "
                 f"최근{p['l_n']} {p['l_pts']:.1f}점 {p['l_reb']:.1f}리 {p['l_ast']:.1f}어 FG {p['l_fg']:.0f}% "
                 f"3P {p['l_tp']:.0f}% ({p['l_tpa']:.1f}개) {p['l_min']:.0f}분 ±{p['l_pm']:+.1f} | 최근3: {last}"
                 + (f" | {' · '.join(tag)}" if tag else ""))
    return "\n".join(L)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "form":
        rows = load()
        for ab in sys.argv[2:]:
            print(form_text(ab, rows))
    else:
        g, n = update(sys.argv[1] if len(sys.argv) > 1 else None)
        print(f"새 경기 {g}개, 선수 기록 {n}줄 추가 → {db_path()}")
