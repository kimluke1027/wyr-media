#!/usr/bin/env python3
"""Dump flagged hits for manual review: saves each listing photo as PNG and prints match details."""
import io, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import screen
from PIL import Image

src, outdir = sys.argv[1], sys.argv[2]
thr = float(sys.argv[3]) if len(sys.argv) > 3 else 0.2
os.makedirs(outdir, exist_ok=True)
rs = [json.loads(l) for l in open(src)]
hits = sorted([r for r in rs if r["status"] == "ok" and r["discount"] >= thr], key=lambda r: -r["discount"])
for i, h in enumerate(hits):
    try:
        im = Image.open(io.BytesIO(screen.http(h["image"], raw=True))).convert("RGB")
        im.thumbnail((800, 800)); im.save(f"{outdir}/hit_{i:02d}.png")
    except Exception as e:
        print("img fail", e)
    print(f"#{i:02d} {h['discount']*100:.0f}% | {h['source']} {h['price']:,}원 vs {h['ref_krw']:,}원 | {h['title'][:70]} | {h['url']}")
    for s in h["label"].get("slabs", []):
        print(f"     label: {s.get('grader')}{s.get('grade')} {s.get('language')} | {s.get('label_set')} | {s.get('label_number')} | {s.get('card_name_en')} | printed {s.get('printed_number','')}")
    for p in h["refs"]:
        print(f"     snk: [{p['grade']}] {p['snk_name'][:70]} | ¥{p['median_jpy']:,.0f} n={p['n']} amb={p['ambiguous']} id={p['apparel_id']}")
