#!/usr/bin/env python3
"""모델 백테스트 + 영점 조정.

    python3 nba/backtest.py [시작YYYYMMDD] [끝YYYYMMDD]

- 시즌 전체 경기의 박스스코어와 DraftKings 마감 배당(ESPN pickcenter)을 받아 캐시한다.
- 각 경기 시점 이전 데이터만으로 특징을 만든다: 시즌/L10 득실, 휴식, B2B, 신규 결장 영향.
- 신규 결장은 "최근 3경기에 뛰었는데 이번 경기 박스스코어에 없는 선수"로 정의한다.
  (실제 출전 여부를 아는 상태라 실전보다 낙관적인 평가다)
- 출력: 현재 모델 vs 시장 정확도, 회귀로 찾은 최적 파라미터, 블렌드 가중치, 픽 시뮬레이션.
"""
import json
import math
import sys
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
CACHE = Path(__file__).resolve().parent / "data" / "cache"
SEASON_STARTS = ["20251021", "20261020"]   # 2025-26, 2026-27 시즌


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def cached(name, url):
    """경기 요약에서 필요한 부분(박스스코어 선수, 배당)만 저장"""
    p = CACHE / name
    if p.exists():
        d = json.loads(p.read_text())
        if "plays" not in d:
            return d
    else:
        d = get(url)
    slim = {"pickcenter": d.get("pickcenter"),
            "boxscore": {"players": d.get("boxscore", {}).get("players", [])}}
    p.write_text(json.dumps(slim))
    return slim


def daterange(a, b):
    d = datetime.strptime(a, "%Y%m%d")
    e = datetime.strptime(b, "%Y%m%d")
    while d <= e:
        yield d.strftime("%Y%m%d")
        d += timedelta(days=1)


def american_to_prob(o):
    if o is None:
        return None
    o = float(o)
    return 100 / (o + 100) if o > 0 else -o / (-o + 100)


def load_games(end):
    CACHE.mkdir(parents=True, exist_ok=True)
    dates = [d for d in daterange(SEASON_STARTS[0], end) if not ("20260420" <= d < SEASON_STARTS[1])]
    with ThreadPoolExecutor(16) as ex:
        boards = list(ex.map(lambda d: (d, get(f"{ESPN}/scoreboard?dates={d}")), dates))
    evs = []
    for d, b in boards:
        for e in b["events"]:
            if e["status"]["type"]["completed"] and e.get("season", {}).get("type") == 2:
                evs.append((d, e))

    def summ(item):
        d, e = item
        return d, e, cached(f"{e['id']}.json", f"{ESPN}/summary?event={e['id']}")

    with ThreadPoolExecutor(16) as ex:
        rows = list(ex.map(summ, evs))
    games = []
    for d, e, s in rows:
        c = e["competitions"][0]
        t = {x["homeAway"]: x for x in c["competitors"]}
        g = {"id": e["id"], "date": d, "ts": e["date"], "season": e["season"]["year"],
             "home": t["home"]["team"]["id"], "away": t["away"]["team"]["id"],
             "ha": t["home"]["team"]["abbreviation"], "aa": t["away"]["team"]["abbreviation"],
             "hs": int(t["home"]["score"]), "as": int(t["away"]["score"]), "players": {}}
        pc = (s.get("pickcenter") or [{}])[0]
        g["spread"] = pc.get("spread")          # 홈 기준 (-면 홈 정배)
        g["total"] = pc.get("overUnder")
        g["ml_home"] = (pc.get("homeTeamOdds") or {}).get("moneyLine")
        g["ml_away"] = (pc.get("awayTeamOdds") or {}).get("moneyLine")
        for team in s.get("boxscore", {}).get("players", []):
            tid = team["team"]["id"]
            st = team["statistics"][0]
            names = st["names"]
            pl = {}
            for a in st["athletes"]:
                if a.get("didNotPlay") or not a.get("stats"):
                    continue
                v = dict(zip(names, a["stats"]))
                try:
                    fgm, fga = map(int, v.get("FG", "0-0").split("-"))
                    rec = {"min": float(v.get("MIN") or 0), "pts": int(v.get("PTS") or 0),
                           "reb": int(v.get("REB") or 0), "ast": int(v.get("AST") or 0),
                           "stl": int(v.get("STL") or 0), "blk": int(v.get("BLK") or 0),
                           "to": int(v.get("TO") or 0), "fgm": fgm, "fga": fga}
                except ValueError:
                    continue
                if rec["min"] > 0:
                    pl[a["athlete"]["id"]] = rec
            g["players"][tid] = pl
        games.append(g)
    games.sort(key=lambda g: g["ts"])
    return games


def eff(r):
    return r["pts"] + 0.5 * r["reb"] + r["ast"] + r["stl"] + r["blk"] - r["to"] - 0.5 * (r["fga"] - r["fgm"])


def build_features(games):
    hist = defaultdict(list)            # team -> [(ts, pf, pa, players set)]
    pstat = defaultdict(lambda: [0, 0.0])  # player -> [gp, sum eff]
    last_team = {}                      # player -> 가장 최근 출전 팀 (트레이드 감지)
    feats = []
    for g in games:
        row = {"g": g}
        ok = True
        sk = g["season"]
        for side, tid, opp in (("h", g["home"], g["away"]), ("a", g["away"], g["home"])):
            H = hist[(sk, tid)]
            if len(H) < 8:
                ok = False
                break
            diffs = [pf - pa for _, pf, pa, _ in H]
            row[f"{side}_season"] = sum(diffs) / len(diffs)
            row[f"{side}_l10"] = sum(diffs[-10:]) / len(diffs[-10:])
            row[f"{side}_pf"] = 0.6 * np.mean([x[1] for x in H]) + 0.4 * np.mean([x[1] for x in H[-10:]])
            row[f"{side}_pa"] = 0.6 * np.mean([x[2] for x in H]) + 0.4 * np.mean([x[2] for x in H[-10:]])
            last = datetime.fromisoformat(H[-1][0].replace("Z", "+00:00"))
            now = datetime.fromisoformat(g["ts"].replace("Z", "+00:00"))
            rest = (now - last).total_seconds() / 86400
            row[f"{side}_b2b"] = 1.0 if rest < 1.6 else 0.0
            row[f"{side}_rest"] = min(rest, 4)
            recent = set().union(*[x[3] for x in H[-3:]])
            playing = set(g["players"].get(tid, {}))
            inj = 0.0
            ret = 0.0
            for pid in recent - playing:
                if last_team.get((sk, pid)) != tid:   # 다른 팀에서 이미 뛰었으면 트레이드 → 결장 아님
                    continue
                gp, se = pstat[(sk, pid)]
                if gp >= 3:
                    inj += max(0.0, se / gp) * 0.2
            # 장기 결장 후 복귀 (최근 3경기 미출전, 이번 출전, 시즌 5경기 이상)
            for pid in playing - recent:
                if last_team.get((sk, pid), tid) != tid:   # 이적 후 첫 출전은 복귀가 아님
                    continue
                gp, se = pstat[(sk, pid)]
                if gp >= 5:
                    ret += max(0.0, se / gp) * 0.2
            row[f"{side}_inj"] = inj
            row[f"{side}_ret"] = ret
        if ok and g["spread"] is not None and g["total"] is not None:
            feats.append(row)
        for tid, opp, pf, pa in ((g["home"], g["away"], g["hs"], g["as"]), (g["away"], g["home"], g["as"], g["hs"])):
            pl = g["players"].get(tid, {})
            hist[(sk, tid)].append((g["ts"], pf, pa, set(pl)))
            for pid, r in pl.items():
                pstat[(sk, pid)][0] += 1
                pstat[(sk, pid)][1] += eff(r)
                last_team[(sk, pid)] = tid
    return feats


def phi(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def current_model(r):
    rh = 0.6 * r["h_season"] + 0.4 * r["h_l10"]
    ra = 0.6 * r["a_season"] + 0.4 * r["a_l10"]
    m = 0.75 * (rh - ra) + 2.0
    m += -1.5 * r["h_b2b"] + 2.0 * r["a_b2b"]
    if r["h_rest"] >= 2 and r["a_rest"] < 2:
        m += 0.5
    if r["a_rest"] >= 2 and r["h_rest"] < 2:
        m -= 0.5
    m += -r["h_inj"] + r["a_inj"]
    t = (r["h_pf"] + r["a_pa"]) / 2 + (r["a_pf"] + r["h_pa"]) / 2 - 0.5 * (r["h_inj"] + r["a_inj"])
    if r["h_b2b"] or r["a_b2b"]:
        t -= 1
    return m, t


def X_margin(r):
    return [1.0, r["h_season"] - r["a_season"], r["h_l10"] - r["a_l10"], r["h_b2b"], r["a_b2b"],
            r["h_inj"], r["a_inj"], r["h_ret"], r["a_ret"]]


M_NAMES = ["홈어드밴티지", "시즌득실차", "L10득실차", "홈B2B", "원정B2B", "홈신규결장", "원정신규결장", "홈복귀", "원정복귀"]


def X_total(r):
    return [1.0, (r["h_pf"] + r["a_pa"]) / 2 + (r["a_pf"] + r["h_pa"]) / 2,
            r["h_b2b"] + r["a_b2b"], r["h_inj"] + r["a_inj"]]


T_NAMES = ["상수", "득실기반총점", "B2B수", "결장합"]


def fit(X, y, ridge=1.0):
    X, y = np.array(X), np.array(y)
    I = np.eye(X.shape[1])
    I[0, 0] = 0
    return np.linalg.solve(X.T @ X + ridge * I, X.T @ y)


def pick_sim(rows, pred_margin, pred_total, thr):
    """예측 커버/오버 확률이 thr 이상인 경우 1.91 배당으로 베팅했다고 가정"""
    res = {"spread": [0, 0], "total": [0, 0]}
    for r, pm, pt in zip(rows, pred_margin, pred_total):
        g = r["g"]
        act_m, act_t = g["hs"] - g["as"], g["hs"] + g["as"]
        line = g["spread"]
        p_home = phi((pm + line) / 12)
        for p, win in ((p_home, act_m + line > 0), (1 - p_home, act_m + line < 0)):
            if p >= thr and act_m + line != 0:
                res["spread"][0 if win else 1] += 1
        p_over = 1 - phi((g["total"] - pt) / 18)
        for p, win in ((p_over, act_t > g["total"]), (1 - p_over, act_t < g["total"])):
            if p >= thr and act_t != g["total"]:
                res["total"][0 if win else 1] += 1
    return res


def fmt_sim(res):
    out = []
    for k, (w, l) in res.items():
        n = w + l
        out.append(f"{k} {w}-{l} ({w / n:.1%}, {(w * 0.91 - l):+.1f}u)" if n else f"{k} 0건")
    return " | ".join(out)


def main():
    end = sys.argv[2] if len(sys.argv) > 2 else (datetime.now() - timedelta(days=1)).strftime("%Y%m%d")
    start = sys.argv[1] if len(sys.argv) > 1 else (datetime.strptime(end, "%Y%m%d") - timedelta(days=30)).strftime("%Y%m%d")
    games = load_games(end)
    feats = build_features(games)
    all_rows = [r for r in feats if r["g"]["date"] <= end]
    rows = [r for r in all_rows if r["g"]["date"] >= start]
    print(f"경기 {len(games)}개 수집, 특징 생성 {len(all_rows)}개, 평가 구간 {start}~{end}: {len(rows)}경기\n")

    act_m = np.array([r["g"]["hs"] - r["g"]["as"] for r in rows])
    act_t = np.array([r["g"]["hs"] + r["g"]["as"] for r in rows])
    mkt_m = np.array([-r["g"]["spread"] for r in rows])
    mkt_t = np.array([r["g"]["total"] for r in rows])
    cur = np.array([current_model(r) for r in rows])
    mae = lambda p, a: float(np.mean(np.abs(p - a)))

    print("== 1) 정확도 (평균 절대 오차, 낮을수록 좋음) ==")
    print(f"점수차  시장 {mae(mkt_m, act_m):.2f} | 현재 모델 {mae(cur[:, 0], act_m):.2f} | 50:50 블렌드 {mae(0.5 * mkt_m + 0.5 * cur[:, 0], act_m):.2f}")
    print(f"총점    시장 {mae(mkt_t, act_t):.2f} | 현재 모델 {mae(cur[:, 1], act_t):.2f} | 60:40 블렌드 {mae(0.6 * mkt_t + 0.4 * cur[:, 1], act_t):.2f}")
    print(f"총점 편향: 모델-실제 평균 {np.mean(cur[:, 1] - act_t):+.1f}, 시장-실제 {np.mean(mkt_t - act_t):+.1f}, 오버 비율 {np.mean(act_t > mkt_t):.1%}")
    print(f"홈 커버 비율 {np.mean(act_m + (-mkt_m) > 0):.1%}\n")

    print("== 2) 모델이 시장에 정보를 더하는가? (실제-시장 = b × (모델-시장)) ==")
    for name, mod, mk, ac in (("점수차", cur[:, 0], mkt_m, act_m), ("총점", cur[:, 1], mkt_t, act_t)):
        x, y = mod - mk, ac - mk
        b = float(np.sum(x * y) / np.sum(x * x))
        corr = float(np.corrcoef(x, y)[0, 1])
        print(f"{name}: b = {b:+.3f}, 상관 {corr:+.3f}  → 최적 블렌드 = 시장 + {b:.2f}×(모델-시장)")
    print()

    print("== 3) 회귀로 재추정한 파라미터 (평가 구간 이전 전체로 학습) ==")
    train = [r for r in all_rows if r["g"]["date"] < start] or all_rows
    wm = fit([X_margin(r) for r in train], [r["g"]["hs"] - r["g"]["as"] for r in train])
    wt = fit([X_total(r) for r in train], [r["g"]["hs"] + r["g"]["as"] for r in train])
    print(f"학습 {len(train)}경기")
    print("점수차: " + ", ".join(f"{n} {w:+.2f}" for n, w in zip(M_NAMES, wm)))
    print("총점:   " + ", ".join(f"{n} {w:+.2f}" for n, w in zip(T_NAMES, wt)))
    fm = np.array([np.dot(wm, X_margin(r)) for r in rows])
    ft = np.array([np.dot(wt, X_total(r)) for r in rows])
    print(f"재추정 모델 MAE: 점수차 {mae(fm, act_m):.2f}, 총점 {mae(ft, act_t):.2f}")
    for name, mod, mk, ac in (("점수차", fm, mkt_m, act_m), ("총점", ft, mkt_t, act_t)):
        x, y = mod - mk, ac - mk
        b = float(np.sum(x * y) / np.sum(x * x))
        print(f"  {name} 시장 대비 b = {b:+.3f}, 상관 {float(np.corrcoef(x, y)[0, 1]):+.3f}")
    print()

    print("== 4) 픽 시뮬레이션 (배당 1.91, 손익분기 52.4%) ==")
    for label, pm, pt in (("현재 모델 단독", cur[:, 0], cur[:, 1]),
                          ("현재 블렌드(50/60%)", 0.5 * mkt_m + 0.5 * cur[:, 0], 0.6 * mkt_t + 0.4 * cur[:, 1]),
                          ("재추정 모델 단독", fm, ft),
                          ("재추정 블렌드(50/60%)", 0.5 * mkt_m + 0.5 * fm, 0.6 * mkt_t + 0.4 * ft)):
        for thr in (0.55, 0.58, 0.62):
            print(f"{label:18s} ≥{thr:.0%}: {fmt_sim(pick_sim(rows, pm, pt, thr))}")
    out = {"start": start, "end": end, "n": len(rows), "margin_w": dict(zip(M_NAMES, map(float, wm))),
           "total_w": dict(zip(T_NAMES, map(float, wt)))}
    (CACHE.parent / "backtest_result.json").write_text(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
