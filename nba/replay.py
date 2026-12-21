#!/usr/bin/env python3
"""지난 경기 리플레이: 경기 전 시점 데이터로 모델 예측 → 실제 결과와 오차 비교.

브리핑을 못 낸 날을 사후에 검증할 때 쓴다. backtest.py와 같은 '그 시점까지의' 특징을 쓴다.
- 레이팅: 그 경기 전까지의 시즌/L10 득실차
- 결장: 최근 3경기 출전 선수 중 이번 박스스코어에 없는 선수 (실제 라인업 기준이라 경기 직전 결장 발표를 다 안다고 가정)
- 라인: ESPN pickcenter(DraftKings) 마감 라인
- 블렌드: 점수차 = 시장 80% + 모델 20%, 총점 = 시장 100% (collect.py와 동일)

사용: python3 nba/replay.py 20261219 20261220
출력: nba/replays/START_END.json + 화면 요약
"""
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backtest import build_features, current_model, load_games, phi  # noqa: E402

MKT_W_MARGIN = 0.8
MARGIN_SD = 12.0
ODDS = 1.91


def main():
    start, end = sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else sys.argv[1]
    games = load_games(end)
    rows = [r for r in build_features(games) if start <= r["g"]["date"] <= end]
    out = []
    for r in rows:
        g = r["g"]
        raw_m, raw_t = current_model(r)
        mkt_m = -float(g["spread"])            # 홈 기준 예상 점수차 (+면 홈 우세)
        mkt_t = float(g["total"])
        m = MKT_W_MARGIN * mkt_m + (1 - MKT_W_MARGIN) * raw_m
        t = mkt_t
        p_home = phi((m - mkt_m) / MARGIN_SD)   # 홈이 시장 라인 커버할 확률
        if p_home >= 0.5:
            side, line, p = g["ha"], float(g["spread"]), p_home
        else:
            side, line, p = g["aa"], -float(g["spread"]), 1 - p_home
        act_m = g["hs"] - g["as"]
        act_t = g["hs"] + g["as"]
        margin_side = act_m if side == g["ha"] else -act_m
        res = "P" if margin_side + line == 0 else ("W" if margin_side + line > 0 else "L")
        out.append({
            "date": g["date"], "game": f"{g['aa']}@{g['ha']}",
            "home": g["ha"], "away": g["aa"],
            "line_home": float(g["spread"]), "total_line": mkt_t,
            "raw_margin_home": round(raw_m, 1), "raw_total": round(raw_t, 1),
            "pred_margin_home": round(m, 1), "pred_total": round(t, 1),
            "pred_score": {"home": round((t + m) / 2), "away": round((t - m) / 2)},
            "pick": {"side": side, "line": line, "p": round(p, 3), "odds": ODDS, "result": res},
            "inj": {"home": round(r["h_inj"], 1), "away": round(r["a_inj"], 1)},
            "b2b": {"home": bool(r["h_b2b"]), "away": bool(r["a_b2b"])},
            "actual": {"home": g["hs"], "away": g["as"], "margin_home": act_m, "total": act_t},
            "err": {"margin_model": round(m - act_m, 1), "margin_market": round(mkt_m - act_m, 1),
                    "margin_raw": round(raw_m - act_m, 1), "total_market": round(mkt_t - act_t, 1),
                    "total_raw": round(raw_t + 4.4 - act_t, 1)},
            "winner_ok": (m > 0) == (act_m > 0),
        })
    d = Path(__file__).resolve().parent / "replays"
    d.mkdir(exist_ok=True)
    (d / f"{start}_{end}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1))

    for day in sorted({o["date"] for o in out}):
        print(f"\n== {day} ==")
        for o in [o for o in out if o["date"] == day]:
            pk = o["pick"]
            print(f"{o['game']:9s} 예상 {o['away']} {o['pred_score']['away']}-{o['pred_score']['home']} {o['home']} | "
                  f"픽 {pk['side']} {pk['line']:+.1f} {pk['p']:.1%} {pk['result']} | "
                  f"실제 {o['actual']['away']}-{o['actual']['home']} | 점수차오차 {o['err']['margin_model']:+.1f} 총점오차 {o['err']['total_market']:+.1f}")
    if out:
        em = np.array([o["err"]["margin_model"] for o in out])
        ek = np.array([o["err"]["margin_market"] for o in out])
        er = np.array([o["err"]["margin_raw"] for o in out])
        et = np.array([o["err"]["total_market"] for o in out])
        etr = np.array([o["err"]["total_raw"] for o in out])
        w = sum(o["pick"]["result"] == "W" for o in out)
        l = sum(o["pick"]["result"] == "L" for o in out)
        print(f"\n경기 {len(out)} | 픽 {w}-{l} | 승자 적중 {np.mean([o['winner_ok'] for o in out]):.0%}")
        print(f"점수차 MAE: 블렌드 {np.abs(em).mean():.1f} / 시장 {np.abs(ek).mean():.1f} / 원본모델 {np.abs(er).mean():.1f}")
        print(f"총점 MAE: 시장 {np.abs(et).mean():.1f} / 원본모델 {np.abs(etr).mean():.1f} | 총점 편향(시장-실제) {et.mean():+.1f}, 오버 {np.mean(et < 0):.0%}")


if __name__ == "__main__":
    main()
