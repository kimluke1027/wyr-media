#!/usr/bin/env python3
"""NBA 데일리 브리핑용 데이터 수집 + 기본 모델.

사용법:
    python3 nba/collect.py            # 미국 동부시간 기준 오늘 경기
    python3 nba/collect.py 20261216   # 특정 날짜(미국 날짜)

출력:
    nba/data/YYYYMMDD.json  - 원자료 + 모델 계산값
    nba/data/YYYYMMDD.md    - Claude가 읽고 분석에 쓰는 데이터 시트

데이터 소스
    ESPN API   : 일정, DraftKings 배당(오픈/현재), 팀 기록, 선수 시즌 기록, 결장 리포트
    CBS Sports : 결장 리포트(교차 확인)
    Action Network : 북별 소수점 배당(DK/FanDuel/BetMGM/bet365/BetRivers/Fanatics), 기준점 라인
    Rotowire   : 예상/확정 라인업, 출전 확률(MAY NOT PLAY)
"""
import json
import math
import re
import sys
import html as htmllib
import unicodedata
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
KST = ZoneInfo("Asia/Seoul")
ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
UA = {"User-Agent": "Mozilla/5.0 (nba-daily-brief)"}
OUT = Path(__file__).resolve().parent / "data"

# ---- 모델 파라미터 (휴리스틱, 필요시 조정) ----
HOME_ADV = 2.0          # 홈 코트 어드밴티지 (점)
B2B_PEN = 1.5           # 백투백 페널티
ROAD_B2B_EXTRA = 0.5    # 원정 백투백 추가 페널티
REST_BONUS = 0.5        # 2일 이상 휴식 vs 상대 1일 이하
W_SEASON, W_L10 = 0.6, 0.4
SHRINK = 0.75          # 레이팅 차이를 평균 쪽으로 수축 (득실차 과대평가 보정)
MARGIN_SD = 12.0        # 점수차 표준편차
TOTAL_SD = 18.0         # 총점 표준편차
# 복기(12/16): 미정 스타 6명 전원 출전 → 미정 가중치 하향
STATUS_W = {"out": 1.0, "doubtful": 0.7, "questionable": 0.2,
            "game time decision": 0.25, "day-to-day": 0.15, "probable": 0.05}
# 백테스트(2026년 전체 1,006경기, DraftKings 마감 라인 대비)
#   점수차: 모델-시장 차이의 최적 반영 비율 0.17 → 시장 80% + 모델 20%
#   총점: 모델이 오히려 반대 신호(상관 -0.08) + 평균 4.4점 저평가 → 시장 100%
MKT_W_MARGIN = 0.8
MKT_W_TOTAL = 1.0
TOTAL_BIAS = 4.4        # 원본 모델 총점 표시용 편향 보정
EDGE_WARN = 5.0         # 모델-시장 차이가 이보다 크면 모델 의심 (★★ 금지)
MOVE_WARN = 1.5         # 오픈 대비 라인 이동 경고 기준
MULTI_STAR = 1.25       # 비중 4점 이상 신규 결장 2명+ → 영향 가중


def get(url, as_json=True, tries=4):
    """HTTP GET. 403/429/5xx·네트워크 오류는 점점 길게 쉬면서 재시도 (ESPN이 연속 요청을 가끔 막음)."""
    import time
    for k in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=30) as r:
                data = r.read().decode("utf-8", "replace")
            return json.loads(data) if as_json else data
        except urllib.error.HTTPError as e:
            if e.code not in (403, 429, 500, 502, 503, 504) or k == tries - 1:
                raise
        except (urllib.error.URLError, TimeoutError):
            if k == tries - 1:
                raise
        time.sleep(2 * (k + 1))


def norm(name):
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    name = re.sub(r"\b(jr|sr|ii|iii|iv)\b\.?", "", name.lower())
    return re.sub(r"[^a-z]", "", name)


def phi(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def american_to_prob(o):
    try:
        o = float(str(o).replace("+", ""))
    except (TypeError, ValueError):
        return None
    return 100 / (o + 100) if o > 0 else -o / (-o + 100)


def prob_to_american(p):
    if p <= 0 or p >= 1:
        return None
    return f"-{round(p / (1 - p) * 100)}" if p >= 0.5 else f"+{round((1 - p) / p * 100)}"


# ---------------- 수집 ----------------
def scoreboard(d):
    return get(f"{ESPN}/scoreboard?dates={d}")["events"]


def team_schedule(tid):
    evs = get(f"{ESPN}/teams/{tid}/schedule")["events"]
    games = []
    for e in evs:
        c = e["competitions"][0]
        if not c["status"]["type"]["completed"] or e.get("seasonType", {}).get("type") != 2:
            continue
        me = next(t for t in c["competitors"] if t["team"]["id"] == str(tid))
        op = next(t for t in c["competitors"] if t["team"]["id"] != str(tid))
        pf, pa = float(me["score"]["value"]), float(op["score"]["value"])
        games.append({"id": e["id"], "date": e["date"], "home": me["homeAway"] == "home",
                      "opp": op["team"]["abbreviation"], "pf": pf, "pa": pa, "win": pf > pa})
    games.sort(key=lambda g: g["date"])
    return games


def season_schedule(tid, season):
    """지난 시즌 등 특정 시즌 정규시즌 일정 (상대전적용)"""
    try:
        evs = get(f"{ESPN}/teams/{tid}/schedule?season={season}")["events"]
    except Exception:  # noqa: BLE001
        return []
    out = []
    for e in evs:
        c = e["competitions"][0]
        if not c["status"]["type"]["completed"] or e.get("seasonType", {}).get("type") != 2:
            continue
        me = next(t for t in c["competitors"] if t["team"]["id"] == str(tid))
        op = next(t for t in c["competitors"] if t["team"]["id"] != str(tid))
        out.append({"date": e["date"], "home": me["homeAway"] == "home", "opp": op["team"]["abbreviation"],
                    "pf": float(me["score"]["value"]), "pa": float(op["score"]["value"])})
    return out


def h2h(home_tid, home_abbr, home_games, away_abbr, season_year):
    """상대전적 (홈팀 기준): 이번 시즌 + 지난 시즌. 경기별 날짜(KST)·장소·스코어"""
    def pack(games):
        gs = [g for g in games if g["opp"] == away_abbr]
        rows = []
        for g in gs:
            d = datetime.fromisoformat(g["date"].replace("Z", "+00:00")).astimezone(KST)
            rows.append({"date": d.strftime("%y/%m/%d"), "at": home_abbr if g["home"] else away_abbr,
                         "pf": int(g["pf"]), "pa": int(g["pa"]), "win": g["pf"] > g["pa"]})
        w = sum(r["win"] for r in rows)
        margin = round(sum(r["pf"] - r["pa"] for r in rows) / len(rows), 1) if rows else None
        return {"w": w, "l": len(rows) - w, "avg_margin": margin, "games": rows}
    return {"home": home_abbr, "away": away_abbr, "this": pack(home_games),
            "last": pack(season_schedule(home_tid, season_year - 1))}


def recent_players(tid, games, n=3):
    """최근 n경기에 실제로 뛴 선수 이름(정규화) 집합"""
    played = set()
    for g in games[-n:]:
        try:
            box = get(f"{ESPN}/summary?event={g['id']}")["boxscore"]["players"]
        except Exception:  # noqa: BLE001
            continue
        for team in box:
            if team["team"]["id"] != str(tid):
                continue
            for a in team["statistics"][0]["athletes"]:
                if not a.get("didNotPlay") and a.get("stats"):
                    played.add(norm(a["athlete"]["displayName"]))
    return played


def player_stats():
    d = get("https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/"
            "statistics/byathlete?limit=1000&isqualified=false")
    cats = {c["name"]: c["names"] for c in d["categories"]}
    out = {}
    for a in d["athletes"]:
        s = {}
        for c in a["categories"]:
            for k, v in zip(cats[c["name"]], c["totals"]):
                try:
                    s[k] = float(v)
                except ValueError:
                    pass
        ath = a["athlete"]
        eff = (s.get("avgPoints", 0) + s.get("avgRebounds", 0) * 0.5 + s.get("avgAssists", 0)
               + s.get("avgSteals", 0) + s.get("avgBlocks", 0) - s.get("avgTurnovers", 0)
               - 0.5 * (s.get("avgFieldGoalsAttempted", 0) - s.get("avgFieldGoalsMade", 0)))
        out[norm(ath["displayName"])] = {
            "name": ath["displayName"], "team": ath.get("teamShortName"),
            "gp": s.get("gamesPlayed", 0), "min": s.get("avgMinutes", 0),
            "pts": s.get("avgPoints", 0), "reb": s.get("avgRebounds", 0),
            "ast": s.get("avgAssists", 0), "eff": round(eff, 1),
        }
    return out


def espn_injuries():
    d = get(f"{ESPN}/injuries")
    out = {}
    for t in d["injuries"]:
        lst = []
        for i in t["injuries"]:
            lst.append({"name": i["athlete"]["displayName"], "status": i.get("status", ""),
                        "date": i.get("date", ""), "note": i.get("shortComment", ""),
                        "detail": (i.get("details") or {}).get("type", "")})
        out[t["displayName"]] = lst
    return out


def strip(s):
    return re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", s))).strip()


def cbs_injuries():
    h = get("https://www.cbssports.com/nba/injuries/", as_json=False)
    out = {}
    blocks = re.split(r'TableBase-title', h)[1:]
    for b in blocks:
        m = re.search(r'class="TeamName"><a[^>]*>([^<]+)', b[:3000])
        if not m:
            continue
        team = strip(m.group(1))
        rows = re.findall(r"<tr[^>]*TableBase-bodyTr[^>]*>(.*?)</tr>", b, re.S)
        lst = []
        for r in rows:
            tds = re.findall(r"<td[^>]*>(.*?)</td>", r, re.S)
            if len(tds) < 5:
                continue
            longname = re.findall(r'CellPlayerName--long[^>]*>(.*?)</span>', tds[0], re.S)
            name = strip(longname[0]) if longname else strip(tds[0])
            lst.append({"name": name, "updated": strip(tds[2]), "injury": strip(tds[3]),
                        "status": strip(tds[4])})
        out[team] = lst
    return out


def rotowire():
    h = get("https://www.rotowire.com/basketball/nba-lineups.php", as_json=False)
    out = {}
    for g in re.split(r'<div class="lineup is-nba', h)[1:]:
        names = re.findall(r'lineup__mteam is-(visit|home)[^>]*>\s*([^<]+?)\s*<span', g)
        lists = re.findall(r'<ul class="lineup__list is-(visit|home)">(.*?)</ul>', g, re.S)
        for side, body in lists:
            nick = next((n for s, n in names if s == side), None)
            if not nick:
                continue
            status = "confirmed" if "is-confirmed" in body else "expected"
            starters, mnp = [], []
            parts = body.split("MAY NOT PLAY")
            for idx, part in enumerate(parts):
                for pct, title, inj in re.findall(
                        r'lineup__player is-pct-play-(\d+).*?<a title="([^"]+)".*?</a>\s*(?:<span class="lineup__inj">([^<]*)</span>)?',
                        part, re.S):
                    rec = {"name": htmllib.unescape(title), "pct": int(pct), "tag": inj}
                    (starters if idx == 0 else mnp).append(rec)
            out[nick.strip()] = {"lineup": status, "starters": starters, "may_not_play": mnp}
    return out


SPORTSBOOKS = {"DK NJ": "DraftKings", "FanDuel NJ": "FanDuel", "BetMGM NJ": "BetMGM",
               "bet365 NJ": "bet365", "BetRivers NJ": "BetRivers", "Fanatics NJ": "Fanatics"}


def action_network():
    """북별 소수점 배당 (머니라인/핸디캡/언더오버). 팀 닉네임 → {books, consensus, open}"""
    h = get("https://www.actionnetwork.com/nba/odds", as_json=False)
    d = json.loads(re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', h, re.S).group(1))
    pp = d["props"]["pageProps"]
    names = {k: v.get("display_name", k) for k, v in pp["allBooks"].items()}
    out = {}
    for g in pp["scoreboardResponse"]["games"]:
        teams = {t["id"]: t for t in g["teams"]}
        home, away = teams[g["home_team_id"]], teams[g["away_team_id"]]
        side_of = {g["home_team_id"]: "home", g["away_team_id"]: "away"}
        books = {}
        for bk, m in g.get("markets", {}).items():
            ev = m.get("event", {})
            rec = {}

            def dec(o):
                v = o.get("decimal_odds")
                if v is None and o.get("odds") not in (None, 0):
                    a = float(o["odds"])
                    v = 1 + (a / 100 if a > 0 else 100 / -a)
                return round(v, 2) if v else None

            for o in ev.get("moneyline", []):
                if dec(o):
                    rec[f"ml_{side_of.get(o.get('team_id'), o['side'])}"] = dec(o)
            for o in ev.get("spread", []):
                if dec(o) and o.get("value") is not None:
                    rec[f"sp_{side_of.get(o.get('team_id'), o['side'])}"] = (o["value"], dec(o))
            for o in ev.get("total", []):
                if dec(o) and o.get("value") is not None:
                    rec[f"tot_{o['side']}"] = (o["value"], dec(o))
            books[names.get(bk, bk)] = rec
        key = (away["full_name"].split()[-1], home["full_name"].split()[-1])
        out[key] = books
    return out


def balanced(books, a_key, b_key):
    """북들 중 양쪽 배당이 가장 비슷한(=기준점) 라인. 반환: (line, a_odds, b_odds, book)"""
    best = None
    for bk, r in books.items():
        if bk not in SPORTSBOOKS or a_key not in r or b_key not in r:
            continue
        (la, oa), (_, ob) = r[a_key], r[b_key]
        score = abs(oa - ob)
        if best is None or score < best[0]:
            best = (score, la, oa, ob, SPORTSBOOKS[bk])
    return best[1:] if best else None


def summarize_odds(books):
    if not books:
        return None
    sb = {SPORTSBOOKS[k]: v for k, v in books.items() if k in SPORTSBOOKS}
    res = {"by_book": sb, "consensus": books.get("Consensus"), "open": books.get("Open")}
    for side in ("home", "away"):
        prices = [(v[f"ml_{side}"], k) for k, v in sb.items() if f"ml_{side}" in v]
        if prices:
            res[f"ml_{side}_best"] = max(prices)
            res[f"ml_{side}_median"] = sorted(p for p, _ in prices)[len(prices) // 2]
    res["total_main"] = balanced(books, "tot_over", "tot_under")
    res["spread_main"] = balanced(books, "sp_home", "sp_away")
    return res


def status_ko(status):
    """여러 소스 상태 중 가장 최신(Rotowire) 우선으로 한국어 상태"""
    if status.startswith("이적 합류"):
        return status
    s = status.lower()
    rw = s.split("rw:")[-1] if "rw:" in s else s
    for k, v in (("out", "결장"), ("doubtful", "결장 유력"), ("questionable", "미정"),
                 ("game time", "미정"), ("probable", "출전 유력"), ("day-to-day", "미정")):
        if k in rw:
            return v
    return "결장" if "expected to be out" in s else status


def crit(value):
    return "🔴" if value >= 4 else "🟠" if value >= 2 else "🟡" if value >= 1 else "⚪"


def injury_line(t):
    """결장 한 줄 요약: 영향 큰 순, 미미한 장기 결장은 생략"""
    items = []
    for i in sorted(t["injuries"], key=lambda x: -x["value"]):
        if i["value"] < 1 or i["status_ko"] == "출전 유력":
            continue
        st = i["stats"]
        tag = " (장기)" if i["baked_in"] else ""
        items.append(f"{crit(i['value'])} {i['name']} {i['status_ko']}{tag} {st.get('pts', 0):.0f}점")
    return ", ".join(items) or "없음"


def pattern(games, n=6):
    """최근 흐름: N연승/N연패/퐁당퐁당 + 최근 결과열 (오래된→최근)"""
    seq = ["승" if g["win"] else "패" for g in games[-n:]]
    if not seq:
        return {}
    k = 1
    while k < len(seq) and seq[-1 - k] == seq[-1]:
        k += 1
    alt = 1
    while alt < len(seq) and seq[-1 - alt] != seq[-alt]:
        alt += 1
    if k >= 2:
        label = f"{k}연{seq[-1]}"
    elif alt >= 4:
        label = f"퐁당퐁당({alt}경기)"
    else:
        label = f"1{seq[-1]}"
    return {"label": label, "seq": "".join(seq)}


# ---------------- 분석 ----------------
def form(games, n=10):
    g = games[-n:]
    if not g:
        return {}
    streak, last = 0, g[-1]["win"]
    for x in reversed(games):
        if x["win"] != last:
            break
        streak += 1
    return {"n": len(g), "w": sum(x["win"] for x in g), "l": sum(not x["win"] for x in g),
            "pf": sum(x["pf"] for x in g) / len(g), "pa": sum(x["pa"] for x in g) / len(g),
            "diff": sum(x["pf"] - x["pa"] for x in g) / len(g),
            "streak": ("W" if last else "L") + str(streak)}


def rest_info(games, tip_utc):
    if not games:
        return None, False
    last = datetime.fromisoformat(games[-1]["date"].replace("Z", "+00:00"))
    days = (tip_utc.astimezone(ET).date() - last.astimezone(ET).date()).days
    return days, days == 1


def injury_weight(status, inj_date, team_gp, player_gp):
    w = 0.0
    s = status.lower()
    for k, v in STATUS_W.items():
        if k in s:
            w = max(w, v)
    # 장기 결장은 이미 최근 팀 성적에 반영 → 영향 축소
    baked = False
    if inj_date:
        try:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(inj_date.replace("Z", "+00:00"))).days
        except ValueError:
            age = 0
        if age >= 14 and w >= 0.75:
            baked = True
    # 이번 시즌 5경기 이상 빠졌다면 대부분 최근 결장 → 최근 성적(L10)에 이미 반영
    if team_gp and team_gp - (player_gp or 0) >= 5 and w >= 0.75:
        baked = True
    return w, baked


def main():
    date = sys.argv[1] if len(sys.argv) > 1 else datetime.now(ET).strftime("%Y%m%d")
    prev = (datetime.strptime(date, "%Y%m%d") - timedelta(days=1)).strftime("%Y%m%d")
    events = scoreboard(date)
    if not events:
        print(f"{date}: 경기 없음")
        return
    team_ids = {t["team"]["id"] for e in events for t in e["competitions"][0]["competitors"]}

    with ThreadPoolExecutor(12) as ex:
        f_sched = {tid: ex.submit(team_schedule, tid) for tid in team_ids}
        f_ps, f_ei = ex.submit(player_stats), ex.submit(espn_injuries)
        f_cbs, f_rw = ex.submit(cbs_injuries), ex.submit(rotowire)
        f_an = ex.submit(action_network)
        sched = {k: v.result() for k, v in f_sched.items()}
        f_recent = {tid: ex.submit(recent_players, tid, sched[tid]) for tid in team_ids}
        recent = {k: v.result() for k, v in f_recent.items()}
        ps = f_ps.result()
        ei = f_ei.result()
        errors = {}
        try:
            cbs = f_cbs.result()
        except Exception as e:  # noqa: BLE001
            cbs, errors["cbs"] = {}, str(e)
        try:
            rw = f_rw.result()
        except Exception as e:  # noqa: BLE001
            rw, errors["rotowire"] = {}, str(e)
        try:
            an = f_an.result()
        except Exception as e:  # noqa: BLE001
            an, errors["actionnetwork"] = {}, str(e)

    games_out = []
    for e in sorted(events, key=lambda x: x["date"]):
        c = e["competitions"][0]
        tip = datetime.fromisoformat(e["date"].replace("Z", "+00:00"))
        odds = (c.get("odds") or [{}])[0]
        g = {"id": e["id"], "name": e["name"], "status": e["status"]["type"]["description"],
             "tip_kst": tip.astimezone(KST).strftime("%m/%d %H:%M"),
             "tip_et": tip.astimezone(ET).strftime("%m/%d %I:%M %p"),
             "venue": c.get("venue", {}).get("fullName"),
             "broadcast": ", ".join(n for b in c.get("broadcasts", []) for n in b.get("names", [])),
             "teams": {}}
        ml = odds.get("moneyline", {})
        sp = odds.get("pointSpread", {})
        tot = odds.get("total", {})
        g["odds"] = {
            "book": odds.get("provider", {}).get("name"), "details": odds.get("details"),
            "spread_home": odds.get("spread"), "total": odds.get("overUnder"),
            "ml_home": ml.get("home", {}).get("close", {}).get("odds"),
            "ml_away": ml.get("away", {}).get("close", {}).get("odds"),
            "ml_home_open": ml.get("home", {}).get("open", {}).get("odds"),
            "ml_away_open": ml.get("away", {}).get("open", {}).get("odds"),
            "spread_home_open": sp.get("home", {}).get("open", {}).get("line"),
            "spread_home_odds": sp.get("home", {}).get("close", {}).get("odds"),
            "spread_away_odds": sp.get("away", {}).get("close", {}).get("odds"),
            "total_open": (tot.get("over", {}).get("open", {}).get("line") or "").lstrip("ou") or None,
            "over_odds": tot.get("over", {}).get("close", {}).get("odds"),
            "under_odds": tot.get("under", {}).get("close", {}).get("odds"),
        }
        for t in c["competitors"]:
            tm = t["team"]
            side = t["homeAway"]
            games = sched.get(tm["id"], [])
            recs = {r.get("type", r.get("name")): r.get("summary") for r in t.get("records", [])}
            rest, b2b = rest_info(games, tip)
            season = form(games, 999)
            l10 = form(games, 10)
            # 결장 병합
            espn_list = ei.get(tm["displayName"], [])
            cbs_key = next((k for k in cbs if k and (
                tm["displayName"].startswith(k.replace("Golden St.", "Golden State"))
                or (k.startswith("L.A.") and k.split()[-1] == tm["name"]))), None)
            cbs_list = cbs.get(cbs_key, []) if cbs_key else []
            rw_team = rw.get(tm["name"], {})
            merged = {}
            for i in espn_list:
                merged.setdefault(norm(i["name"]), {"name": i["name"]})["espn"] = i
            for i in cbs_list:
                merged.setdefault(norm(i["name"]), {"name": i["name"]})["cbs"] = i
            for i in rw_team.get("may_not_play", []):
                merged.setdefault(norm(i["name"]), {"name": i["name"]})["rotowire"] = i
            inj_list, impact_now, impact_baked = [], 0.0, 0.0
            for key, m in merged.items():
                st = ps.get(key, {})
                status = (m.get("espn", {}).get("status") or m.get("cbs", {}).get("status")
                          or m.get("rotowire", {}).get("tag") or "")
                if "rotowire" in m:  # 가장 최신 소스 우선 반영
                    pct = m["rotowire"]["pct"]
                    rw_status = {0: "Out", 25: "Doubtful", 50: "Questionable", 75: "Probable"}.get(pct)
                    if rw_status:
                        status = status if status.lower().startswith(rw_status.lower()) else f"{status} / RW:{rw_status}"
                w, baked = injury_weight(status, m.get("espn", {}).get("date", ""),
                                         season.get("n"), st.get("gp"))
                # 최근 3경기에 뛰었다면 새 결장 → 최근 성적에 반영 안 됨
                if recent.get(tm["id"]) and key in recent[tm["id"]]:
                    baked = False
                elif recent.get(tm["id"]) and w >= 0.75 and key not in recent[tm["id"]]:
                    baked = True
                val = st.get("eff", 3.0) * 0.2  # 대체선수 대비 점수 영향 (휴리스틱)
                # 트레이드로 막 합류한 선수: 이 팀에서 뛴 적이 없으므로 '결장 손실'이 아님
                acquired = bool(st.get("team")) and st["team"] != tm["abbreviation"]
                if acquired:
                    w, baked = 0.0, True
                    status = f"이적 합류 대기 (전 소속 {st['team']})"
                imp = round(val * w, 2)
                if baked:
                    impact_baked += imp
                else:
                    impact_now += imp
                inj_list.append({"name": m["name"], "status": status, "weight": w, "baked_in": baked,
                                 "value": round(val, 2), "status_ko": status_ko(status),
                                 "impact": imp, "stats": st,
                                 "espn": m.get("espn"), "cbs": m.get("cbs"), "rotowire": m.get("rotowire")})
            inj_list.sort(key=lambda x: -x["impact"])
            stars_out = [i for i in inj_list if not i["baked_in"] and i["value"] >= 4 and i["weight"] >= 0.7]
            if len(stars_out) >= 2:
                impact_now *= MULTI_STAR
            rating = W_SEASON * season.get("diff", 0) + W_L10 * l10.get("diff", 0)
            g["teams"][side] = {
                "abbr": tm["abbreviation"], "name": tm["displayName"], "nick": tm["name"],
                "records": recs, "season": season, "l10": l10, "pattern": pattern(games),
                "rest_days": rest, "b2b": b2b, "rating": round(rating, 2),
                "injuries": inj_list, "inj_impact_new": round(impact_now, 2),
                "inj_impact_baked": round(impact_baked, 2),
                "lineup": rw_team.get("lineup"), "starters": rw_team.get("starters", []),
            }
        h, a = g["teams"]["home"], g["teams"]["away"]
        home_tid = next(t["team"]["id"] for t in c["competitors"] if t["homeAway"] == "home")
        g["h2h"] = h2h(home_tid, h["abbr"], sched.get(home_tid, []), a["abbr"], e.get("season", {}).get("year", 2027))
        adj = {"home_adv": HOME_ADV}
        for side, sign in (("home", 1), ("away", -1)):
            t = g["teams"][side]
            if t["b2b"]:
                adj[f"{side}_b2b"] = -sign * (B2B_PEN + (ROAD_B2B_EXTRA if side == "away" else 0))
            adj[f"{side}_inj"] = -sign * t["inj_impact_new"]
        if (h["rest_days"] or 0) >= 2 and (a["rest_days"] or 9) <= 1:
            adj["rest"] = REST_BONUS
        if (a["rest_days"] or 0) >= 2 and (h["rest_days"] or 9) <= 1:
            adj["rest"] = -REST_BONUS
        margin = SHRINK * (h["rating"] - a["rating"]) + sum(adj.values())  # 홈 기준
        # 총점: 각 팀 득점 = (자기 득점 + 상대 실점)/2, 시즌/최근 가중
        def pts(off, de):
            o = W_SEASON * off["season"].get("pf", 112) + W_L10 * off["l10"].get("pf", 112)
            d = W_SEASON * de["season"].get("pa", 112) + W_L10 * de["l10"].get("pa", 112)
            return (o + d) / 2
        total = pts(h, a) + pts(a, h) - 0.5 * (h["inj_impact_new"] + a["inj_impact_new"])
        if h["b2b"] or a["b2b"]:
            total -= 1.0
        books = summarize_odds(an.get((a["nick"], h["nick"]), {}))
        g["books"] = books
        spm = (books or {}).get("spread_main")
        tmm = (books or {}).get("total_main")
        line = spm[0] if spm else g["odds"]["spread_home"]      # 홈 핸디캡 기준점
        ou = tmm[0] if tmm else g["odds"]["total"]              # 언더오버 기준점
        op = (books or {}).get("open") or {}
        # 오픈: ESPN(DraftKings) 오픈 우선, 없으면 Action Network Open
        def _f(x):
            try:
                return float(x)
            except (TypeError, ValueError):
                return None
        open_sp = _f(g["odds"].get("spread_home_open")) or (op["sp_home"][0] if op.get("sp_home") else None)
        open_tot = _f(g["odds"].get("total_open")) or (op["tot_over"][0] if op.get("tot_over") else None)
        move_sp = round(line - open_sp, 1) if line is not None and open_sp is not None else None
        move_tot = round(ou - open_tot, 1) if ou is not None and open_tot is not None else None
        mkt_margin = -line if line is not None else None
        fin_margin = margin if mkt_margin is None else MKT_W_MARGIN * mkt_margin + (1 - MKT_W_MARGIN) * margin
        total += TOTAL_BIAS
        fin_total = total if ou is None else MKT_W_TOTAL * ou + (1 - MKT_W_TOTAL) * total
        hp = phi(fin_margin / MARGIN_SD)
        mh, ma = american_to_prob(g["odds"]["ml_home"]), american_to_prob(g["odds"]["ml_away"])
        mkt = mh / (mh + ma) if mh and ma else None
        flags = []
        if mkt_margin is not None and abs(margin - mkt_margin) > EDGE_WARN:
            flags.append(f"점수차 모델-시장 {margin - mkt_margin:+.1f} (모델 의심)")
        if ou is not None and abs(total - ou) > EDGE_WARN + 3:
            flags.append(f"총점 모델-시장 {total - ou:+.1f} (모델 의심)")
        g["model"] = {
            "adjustments": {k: round(v, 2) for k, v in adj.items()},
            "raw_margin_home": round(margin, 1), "raw_total": round(total, 1),
            "margin_home": round(fin_margin, 1), "total": round(fin_total, 1),
            "score": {"home": round((fin_total + fin_margin) / 2), "away": round((fin_total - fin_margin) / 2)},
            "p_home": round(hp, 3),
            "market_p_home_novig": round(mkt, 3) if mkt else None,
            "edge_home": round(hp - mkt, 3) if mkt else None,
            "line_home": line, "line_total": ou,
            "p_home_cover": round(phi((fin_margin + line) / MARGIN_SD), 3) if line is not None else None,
            "p_over": round(1 - phi((ou - fin_total) / TOTAL_SD), 3) if ou is not None else None,
            "move_spread_home": move_sp, "move_total": move_tot, "flags": flags,
        }
        g["pick"] = best_pick(g, h, a, books, line, ou, fin_margin, fin_total)
        games_out.append(g)

    # 선수 경기 기록 축적 + 팀별 선수 폼
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import playerlog
        playerlog.update()
        prow = playerlog.load()
        for g in games_out:
            for t in g["teams"].values():
                t["form_text"] = playerlog.form_text(t["abbr"], prow)
    except Exception as e:  # noqa: BLE001
        errors["playerlog"] = str(e)
    OUT.mkdir(exist_ok=True)
    res = {"date_us": date, "generated_kst": datetime.now(KST).strftime("%Y-%m-%d %H:%M"),
           "source_errors": errors, "games": games_out}
    (OUT / f"{date}.json").write_text(json.dumps(res, ensure_ascii=False, indent=1))
    (OUT / f"{date}.md").write_text(render(res))
    print(OUT / f"{date}.md")


def best_pick(g, h, a, books, line, ou, fin_margin, fin_total):
    """경기당 가장 가능성 높은 픽: 기준점 핸디캡(양쪽)과 언더오버(양쪽) 중 최종 확률 최대"""
    opts = []
    sp = (books or {}).get("spread_main")
    tm = (books or {}).get("total_main")
    if line is not None:
        p_home = phi((fin_margin + line) / MARGIN_SD)
        oh, oa = (sp[1], sp[2]) if sp else (1.91, 1.91)
        opts.append({"type": "spread", "side": h["abbr"], "line": line, "odds": oh, "p": p_home})
        opts.append({"type": "spread", "side": a["abbr"], "line": -line, "odds": oa, "p": 1 - p_home})
    if ou is not None:
        p_over = 1 - phi((ou - fin_total) / TOTAL_SD)
        oo, ou_ = (tm[1], tm[2]) if tm else (1.91, 1.91)
        opts.append({"type": "total", "side": "over", "line": ou, "odds": oo, "p": p_over})
        opts.append({"type": "total", "side": "under", "line": ou, "odds": ou_, "p": 1 - p_over})
    if not opts:
        return None
    b = max(opts, key=lambda o: (o["p"], o["type"] == "spread"))
    b["p"] = round(b["p"], 3)
    b["ev"] = round(b["p"] * b["odds"] - 1, 3)
    b["game"] = f"{a['abbr']}@{h['abbr']}"
    b["label"] = (f"{b['side']} {b['line']:+g}" if b["type"] == "spread"
                  else f"{'오버' if b['side'] == 'over' else '언더'} {b['line']}")
    return b


def h2h_text(x):
    """상대전적 한 줄 (홈팀 기준 승패, 경기별 스코어)"""
    out = []
    for key, name in (("this", "이번 시즌"), ("last", "지난 시즌")):
        d = x[key]
        if not d["games"]:
            out.append(f"{name} 맞대결 없음")
            continue
        gs = ", ".join(f"{r['date'][3:]} @{r['at']} {x['home']} {r['pf']}-{r['pa']}{'승' if r['win'] else '패'}" for r in d["games"])
        out.append(f"{name} {x['home']} {d['w']}승 {d['l']}패 (평균 {d['avg_margin']:+}) [{gs}]")
    return "상대전적: " + " · ".join(out)


def render(res):
    L = [f"# NBA 데이터 시트 — 미국 {res['date_us']} (생성 {res['generated_kst']} KST)", ""]
    if res["source_errors"]:
        L.append(f"⚠️ 소스 오류: {res['source_errors']}\n")
    picks = sorted([g["pick"] for g in res["games"] if g.get("pick")], key=lambda x: -x["p"])
    L.append("## 🎯 모델 픽 (확률순, 위에서 1~2개가 오늘의 픽)")
    for i, pk in enumerate(picks, 1):
        L.append(f"{i}. {pk['game']} **{pk['label']}** ({pk['odds']}) — 확률 {pk['p']:.1%}, 기대값 {pk['ev']:+.1%}")
    L.append("")
    for g in res["games"]:
        h, a, o, m = g["teams"]["home"], g["teams"]["away"], g["odds"], g["model"]
        L.append(f"## {a['abbr']} @ {h['abbr']} — {g['tip_kst']} KST ({g['status']})")
        L.append(f"- 경기장 {g['venue']} · 중계 {g['broadcast'] or '-'}")
        L.append(f"- 배당({o['book']}): {o['details']} | O/U {o['total']} (오픈 {o['total_open']}) | "
                 f"ML {a['abbr']} {o['ml_away']} (오픈 {o['ml_away_open']}) / {h['abbr']} {o['ml_home']} (오픈 {o['ml_home_open']}) | "
                 f"홈 스프레드 오픈 {o['spread_home_open']}")
        b = g.get("books")
        if b:
            def ml(side):
                return f"{b.get(f'ml_{side}_median', '-')} (최고 {b[f'ml_{side}_best'][0]} {b[f'ml_{side}_best'][1]})" if f"ml_{side}_best" in b else "-"
            tm, spm = b.get("total_main"), b.get("spread_main")
            L.append(f"- **소수점 배당(북 중앙값)**: {a['abbr']} {ml('away')} / {h['abbr']} {ml('home')}")
            if tm:
                L.append(f"- **언더오버 기준점**: {tm[0]} (오버 {tm[1]} / 언더 {tm[2]}, {tm[3]})")
            if spm:
                L.append(f"- **핸디캡 기준점**: {h['abbr']} {spm[0]:+g} ({h['abbr']} {spm[1]} / {a['abbr']} {spm[2]}, {spm[3]})")
            L.append("  - 북별: " + " | ".join(
                f"{k} {v.get('ml_away','-')}/{v.get('ml_home','-')} O/U {v.get('tot_over',('-',))[0]}"
                for k, v in b["by_book"].items()))
        if g.get("h2h"):
            L.append("- " + h2h_text(g["h2h"]))
        for side, t in (("원정", a), ("홈", h)):
            s, l = t["season"], t["l10"]
            pt = t.get("pattern", {})
            L.append(f"- {side} {t['abbr']} 최근 흐름: **{pt.get('label')}** (최근 {pt.get('seq')})")
            L.append(f"- {side} {t['abbr']} 결장 요약: {injury_line(t)}")
            L.append(f"- **{side} {t['name']}** {t['records']} | 시즌 득실 {s.get('pf',0):.1f}-{s.get('pa',0):.1f} "
                     f"({s.get('diff',0):+.1f}) | L10 {l.get('w')}-{l.get('l')} {l.get('pf',0):.1f}-{l.get('pa',0):.1f} "
                     f"({l.get('diff',0):+.1f}) {l.get('streak')} | 휴식 {t['rest_days']}일{' **B2B**' if t['b2b'] else ''} | "
                     f"레이팅 {t['rating']:+.1f}")
            L.append(f"  - 라인업({t['lineup']}): " + ", ".join(
                f"{p['name']}{'('+p['tag']+')' if p['tag'] else ''}" for p in t["starters"]))
            for i in t["injuries"]:
                st = i["stats"]
                src = "/".join(k.upper() for k in ("espn", "cbs", "rotowire") if i.get(k))
                note = (i.get("espn") or {}).get("note") or (i.get("cbs") or {}).get("injury", "")
                L.append(f"  - 결장 {i['name']} [{i['status']}] {st.get('pts',0):.1f}p/{st.get('reb',0):.1f}r/"
                         f"{st.get('ast',0):.1f}a {st.get('min',0):.0f}분 GP{st.get('gp',0):.0f} | "
                         f"영향 {i['impact']:.1f}{' (기반영)' if i['baked_in'] else ''} | {src} | {note[:160]}")
            L.append(f"  - 결장 영향 합계: 신규 {t['inj_impact_new']:.1f}점 / 기반영 {t['inj_impact_baked']:.1f}점")
            if t.get("form_text"):
                L.append("  - 선수/팀 폼 (nba/db 누적 기록):")
                L.extend("    " + ln for ln in t["form_text"].splitlines())
        L.append(f"- **모델(원본)**: 조정 {m['adjustments']} → {h['abbr']} 기준 {m['raw_margin_home']:+.1f}, 총점 {m['raw_total']}")
        L.append(f"- **최종(시장 블렌드)**: {h['abbr']} 기준 {m['margin_home']:+.1f}, 총점 {m['total']} "
                 f"(예상 {a['abbr']} {m['score']['away']}-{m['score']['home']} {h['abbr']}) | 홈승률 {m['p_home']:.1%} "
                 f"(시장 {m['market_p_home_novig']}) | {h['abbr']} {m['line_home']:+g} 커버 {m['p_home_cover']} | "
                 f"{m['line_total']} 오버 {m['p_over']}")
        mv = []
        if m["move_spread_home"]:
            mv.append(f"핸디캡 {h['abbr']} {m['move_spread_home']:+g} ({h['abbr'] if m['move_spread_home'] < 0 else a['abbr']} 쪽으로)")
        if m["move_total"]:
            mv.append(f"총점 {m['move_total']:+g}")
        L.append(f"- 라인 이동(오픈 대비): {', '.join(mv) or '없음'}"
                 + (" ⚠️ 1.5 이상 이동" if any(abs(x or 0) >= MOVE_WARN for x in (m['move_spread_home'], m['move_total'])) else ""))
        if m["flags"]:
            L.append(f"- ⚠️ {' / '.join(m['flags'])}")
        if g.get("pick"):
            pk = g["pick"]
            L.append(f"- 🎯 모델 픽: **{pk['label']}** ({pk['odds']}) 확률 {pk['p']:.1%}")
        L.append("")
    return "\n".join(L)


if __name__ == "__main__":
    main()
