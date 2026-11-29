#!/usr/bin/env python3
"""Graded-card bargain screener (read-only).

Pipeline: Bunjang/Daangn listings -> slab label read from photo (Gemini) ->
SNKRDUNK product match -> SNKRDUNK same-grade recent trade median -> flag listings
priced >= DISCOUNT below the SNKRDUNK reference.

usage: python3 screen.py --bunjang bunjang.json --daangn-queries "psa10 포켓몬" ... --out results.json
"""
import urllib.error
import argparse, base64, concurrent.futures as cf, json, os, re, ssl, statistics, sys, time
import urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
CA = "/root/.ccr/ca-bundle.crt"
SSL = ssl.create_default_context(cafile=CA) if os.path.exists(CA) else ssl.create_default_context()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-flash-latest")

BUY_WORDS = re.compile(r"매입|삽니다|구합니다|구매합니다|구해요|사요|교환|대리|대행|위탁|감정 ?대행|그레이딩 ?대행")


def http(url, data=None, headers=None, timeout=30, raw=False):
    h = {"User-Agent": UA}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h)
    with urllib.request.urlopen(req, timeout=timeout, context=SSL) as r:
        b = r.read()
    return b if raw else b.decode("utf-8", "ignore")


# ---------------- Daangn ----------------
def daangn_collect(queries):
    out = {}
    for q in queries:
        url = "https://www.daangn.com/kr/buy-sell/?" + urllib.parse.urlencode({"search": q, "only_on_sale": "true"})
        try:
            t = http(url)
        except Exception as e:
            print("daangn fail", q, e, file=sys.stderr); continue
        n = 0
        for blob in re.findall(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', t, re.S):
            try:
                d = json.loads(blob)
            except Exception:
                continue
            if d.get("@type") != "ItemList":
                continue
            for e in d.get("itemListElement", []):
                i = e.get("item", {})
                u = i.get("url", "")
                if not u or u in out:
                    continue
                try:
                    price = int(float(i.get("offers", {}).get("price")))
                except Exception:
                    price = None
                img = i.get("image")
                if isinstance(img, list):
                    img = img[0] if img else ""
                out[u] = {"source": "daangn", "id": u.rstrip("/").rsplit("-", 1)[-1], "url": u,
                          "title": i.get("name", ""), "price": price, "query": q, "image": img or "", "ad": False}
                n += 1
        print("daangn", q, "new", n, file=sys.stderr)
        time.sleep(1)
    return list(out.values())


# ---------------- Filtering ----------------
GRADE_RE = re.compile(r"(psa|bgs|beckett|cgc|ars|brg)\s*-?\s*(10|9\.5)", re.I)


def prefilter(items):
    keep = []
    for it in items:
        t = it["title"]
        if not it.get("price") or it["price"] < 5000:
            continue
        if BUY_WORDS.search(t):
            continue
        if not GRADE_RE.search(t):
            continue
        if not re.search(r"포켓몬|pokemon|피카츄|리자몽|원피스|one ?piece|루피|조로|나미|샹크스|에이스|로우|ex|sar|sec|sr|ar|\bur\b|프로모", t, re.I):
            continue
        keep.append(it)
    return keep


# ---------------- Gemini label read ----------------
PROMPT = """You are reading photos of trading-card listings from a Korean marketplace.
Look for graded slabs (PSA, BGS/Beckett, CGC, ARS, BRG). Read every slab label visible.
Return JSON: {"slabs":[{"grader":"PSA|BGS|CGC|ARS|BRG|OTHER","grade":"10|9.5|9|...",
"bgs_label":"black|gold|silver|none","game":"pokemon|onepiece|other","language":"JP|KO|EN|CN|OTHER",
"year":"", "label_set":"set text on label", "label_number":"card number on label e.g. 261 or OP05-119",
"card_name_en":"card name on label", "printed_number":"number printed at the bottom of the card itself, e.g. 308/190 or OP05-119, '' if unreadable", "variant_note":"e.g. SAR, SEC, parallel, manga, alt art, promo",
"cert":"cert number if readable else ''"}],
"photo_has_slab_label": true/false, "notes":""}
Language: PSA labels say JAPANESE/KOREAN/ (no language = English for pokemon) or codes like 'SV-P JP', 'SV-P KO'.
Only include slabs whose label you can actually read. Do not guess unreadable text."""


def gemini_read(image_url):
    img = http(image_url, raw=True, timeout=30)
    mime = "image/webp" if img[:4] == b"RIFF" else ("image/png" if img[:4] == b"\x89PNG" else "image/jpeg")
    body = {"contents": [{"parts": [{"text": PROMPT}, {"inline_data": {"mime_type": mime, "data": base64.b64encode(img).decode()}}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0}}
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    for attempt in range(3):
        try:
            r = json.loads(http(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", "x-goog-api-key": "dummy"}, timeout=90))
            txt = "".join(p.get("text", "") for p in r["candidates"][0]["content"]["parts"] if not p.get("thought"))
            return json.loads(txt)
        except Exception as e:
            err = e
            time.sleep(3 * (attempt + 1))
    return {"error": str(err)}


# ---------------- SNKRDUNK ----------------
# Only successful responses are cached; failures retry with backoff so a transient
# reset/rate-limit does not silently turn into "no match".
_cache = {}


def snk_get(key, url, parse):
    if key in _cache:
        return _cache[key]
    for attempt in range(4):
        try:
            v = parse(http(url))
            _cache[key] = v
            time.sleep(0.3)
            return v
        except urllib.error.HTTPError as e:
            if e.code == 404:
                _cache[key] = None
                return None
            time.sleep(2 * (attempt + 1))
        except Exception:
            time.sleep(2 * (attempt + 1))
    return None


def _search_ids(t):
    ids = []
    for m in re.finditer(r'href="(?:https://snkrdunk.com)?/apparels/(\d+)"', t):
        if m.group(1) not in ids:
            ids.append(m.group(1))
    return ids[:8]


def snk_search(keywords):
    url = "https://snkrdunk.com/search?" + urllib.parse.urlencode({"keywords": keywords})
    return snk_get("s" + keywords, url, _search_ids) or []


def snk_apparel(aid):
    return snk_get("a" + str(aid), f"https://snkrdunk.com/v1/apparels/{aid}", json.loads)


def snk_trades(pid):
    return snk_get("t" + str(pid), f"https://snkrdunk.com/v3/products/{pid}/trading-history?range=all", json.loads)


def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def lang_of_snk(a):
    n = (a.get("localizedName") or "") + " " + (a.get("name") or "")
    if "英語版" in n or re.search(r"\bEN\b", n):
        return "EN"
    if "韓国版" in n or "Korean" in n:
        return "KO"
    if "中国" in n or "繁体" in n or "簡体" in n:
        return "CN"
    return "JP"


def number_tokens(slab):
    num = (slab.get("label_number") or "").upper().replace("#", "").strip()
    return num


def clean_name(name):
    n = re.sub(r"^(FA|SA|SR|HR|UR|CSR|CHR)/", "", (name or "").upper())
    n = re.sub(r"-HOLO|\bHOLO\b|\b(SSR|SAR|SR|AR|UR|HR|CSR|CHR|SEC|SP|P|L|PR)\b|\(.*?\)", " ", n)
    return re.sub(r"\s+", " ", n.replace(".", " ")).strip()


def op_code(slab):
    txt = " ".join([slab.get("label_number") or "", slab.get("printed_number") or "", slab.get("label_set") or ""]).upper()
    m = re.search(r"(OP|ST|EB|PRB)\s*-?\s*(\d{1,2})\s*-?\s*(\d{3})", txt)
    if m:
        return f"{m.group(1)}{int(m.group(2)):02d}-{m.group(3)}"
    setm = re.search(r"\b(OP|ST|EB|PRB)\s*-?\s*(\d{1,2})\b", (slab.get("label_set") or "").upper())
    numm = re.search(r"(\d{3})", (slab.get("label_number") or ""))
    if setm and numm:
        return f"{setm.group(1)}{int(setm.group(2)):02d}-{numm.group(1)}"
    return None


def candidate_queries(slab):
    num = number_tokens(slab)
    printed = (slab.get("printed_number") or "").upper().strip()
    name = clean_name(slab.get("card_name_en"))
    qs = []
    if slab.get("game") == "onepiece":
        c = op_code(slab)
        if c:
            qs.append(c)
        pm = re.search(r"P-?(\d{3})", num + " " + printed)
        if pm and not c:
            qs.append(f"P-{pm.group(1)}")
    else:
        n = re.sub(r"^0+", "", re.sub(r"[^0-9/]", "", num).split("/")[0])
        if name and n:
            qs.append(f"{name} {n}")
        if re.match(r"^\d+/\d+$", printed):
            qs.append(printed)
        setm = re.search(r"(SV-P|S-P|SM-P|M-P|SV\d+[A-Z]?|S\d+[A-Z]?|SM\d+[A-Z]?|M\d+[A-Z]?)", (slab.get("label_set") or "").upper())
        if setm and n:
            qs.append(f"{setm.group(1)} {n.zfill(3)}")
    return [q for q in dict.fromkeys(qs) if q]


def match_snk(slab):
    num = number_tokens(slab)
    if slab.get("game") == "onepiece":
        base = (op_code(slab) or num).replace("-", "")
    else:
        base = re.sub(r"^0+", "", re.sub(r"[^0-9/]", "", num).split("/")[0]) or re.sub(r"^0+", "", (slab.get("printed_number") or "").split("/")[0])
    want_lang = slab.get("language") or "JP"
    cands = []
    for q in candidate_queries(slab):
        for aid in snk_search(q):
            a = snk_apparel(aid)
            if not a:
                continue
            pn = (a.get("productNumber") or "").upper()
            if slab.get("game") == "onepiece":
                if norm(base) not in norm(pn) and norm(base) not in norm(a.get("name")):
                    continue
            else:
                last = re.split(r"[-_ ]", pn)[-1] if pn else ""
                nums = re.findall(r"(\d+)(?:/\d+)?\]", a.get("name") or "")
                ok = (re.sub(r"^0+", "", last) == base) or any(re.sub(r"^0+", "", x) == base for x in nums)
                if not ok:
                    continue
            if lang_of_snk(a) != want_lang:
                continue
            if not set_consistent(slab, a):
                continue
            if all(c["id"] != a["id"] for c in cands):
                cands.append(a)
        if cands:
            break
    return cands


def set_consistent(slab, a):
    """Card number alone is not unique (reprints, old sets). Require the number as printed on the
    card (e.g. 308/190, 206/XY-P, OP05-119) to appear in the SNKRDUNK product name."""
    name = (a.get("name") or "") + " " + (a.get("localizedName") or "")
    nn = norm(name)
    printed = (slab.get("printed_number") or "").upper().replace(" ", "")
    if slab.get("game") == "onepiece":
        c = op_code(slab)
        return bool(c) and norm(c) in nn
    m = re.match(r"^0*(\d+)/([A-Z0-9-]+)$", printed)
    if m:
        num, tail = m.group(1), m.group(2)
        if tail.isdigit():  # 308/190 style
            return bool(re.search(rf"\b0*{num}/0*{int(tail)}\b", name))
        # promo style 206/XY-P -> "[XY-P 206]"
        return norm(tail) in nn and bool(re.search(rf"\b0*{num}\b", name))
    # no printed number: fall back to a set code from the label if there is one
    setm = re.search(r"\b(SV-P|S-P|SM-P|XY-P|BW-P|M-P)\b", (slab.get("label_set") or "").upper())
    if setm:
        return norm(setm.group(1)) in nn
    return False


def grade_code(slab):
    g, gr = (slab.get("grader") or "").upper(), str(slab.get("grade") or "")
    if g == "PSA" and gr == "10":
        return "PSA10"
    if g in ("BGS", "BECKETT") and gr == "10":
        return "BGS10 BL" if slab.get("bgs_label") == "black" else "BGS10 GL"
    if g in ("BGS", "BECKETT") and gr == "9.5":
        return "BGS9.5"
    if g == "PSA" and gr == "9":
        return "PSA9"
    if g == "ARS" and gr == "10":
        return "ARS10"
    return None


def ref_price(pid, gcode, days=60):
    d = snk_trades(pid)
    if not d:
        return None
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    ps = []
    for t in d.get("trades", []):
        if t.get("title") != gcode or t.get("label") not in ("1枚", None):
            continue
        try:
            ts = datetime.fromisoformat(t["soldAt"].replace("Z", "+00:00"))
        except Exception:
            continue
        if ts < cutoff:
            continue
        ps.append(t["price"])
        if len(ps) >= 10:
            break
    if len(ps) < 5:
        return None
    return {"median_jpy": statistics.median(ps), "n": len(ps), "trades_jpy": ps}


def bunjang_second_image(url):
    return re.sub(r"(/product/\d+)_1_", r"\1_2_", url) if "media.bunjang.co.kr" in url else None


def process(it, fx, label=None):
    r = dict(it)
    for k in ("refs", "ref_krw", "discount", "unmatched", "candidates", "error"):
        r.pop(k, None)
    lab = label if label is not None else (gemini_read(it["image"]) if it.get("image") else {"error": "no image"})
    slabs = [s for s in (lab.get("slabs") or []) if grade_code(s)]
    if not slabs and label is None and it.get("image"):
        img2 = bunjang_second_image(it["image"])
        if img2:
            try:
                lab2 = gemini_read(img2)
                if [s for s in (lab2.get("slabs") or []) if grade_code(s)]:
                    lab = lab2
            except Exception:
                pass
        slabs = [s for s in (lab.get("slabs") or []) if grade_code(s)]
    r["label"] = lab
    if not slabs:
        r["status"] = "no_readable_slab"; return r
    total, parts = 0, []
    for s in slabs:
        gc = grade_code(s)
        if s.get("language") == "KO":
            r["status"] = "korean_no_snk"; r["unmatched"] = s; return r
        cands = match_snk(s)
        best = None
        for a in cands:
            rp = ref_price(a.get("productCatalogId"), gc)
            if rp and (best is None or rp["median_jpy"] < best["median_jpy"]):  # conservative: lowest ref among ambiguous
                best = dict(rp, apparel_id=a["id"], snk_name=a.get("localizedName") or a.get("name"))
        if not best:
            r["status"] = "no_snk_ref"; r["unmatched"] = s; r["candidates"] = [c["id"] for c in cands]; return r
        best["grade"] = gc
        best["ambiguous"] = len(cands) > 1
        parts.append(best)
        total += best["median_jpy"]
    r["refs"] = parts
    r["ref_krw"] = round(total * fx)
    r["discount"] = round(1 - it["price"] / r["ref_krw"], 3)
    r["status"] = "ok"
    return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bunjang", help="bunjang_collect.js output")
    ap.add_argument("--daangn-queries", nargs="*", default=[])
    ap.add_argument("--fx", type=float, required=True, help="KRW per 1 JPY")
    ap.add_argument("--discount", type=float, default=0.20)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--out", default="results.json")
    ap.add_argument("--items", help="reuse a previously collected items file instead of collecting")
    ap.add_argument("--rematch", help="checkpoint jsonl from an earlier run: reuse its photo labels, redo SNKRDUNK matching")
    a = ap.parse_args()
    base = os.path.splitext(a.out)[0]
    if a.items and os.path.exists(a.items):
        items = json.load(open(a.items))
    else:
        items = []
        if a.bunjang:
            items += json.load(open(a.bunjang))
        items += daangn_collect(a.daangn_queries)
        json.dump(items, open(base + ".items.json", "w"), ensure_ascii=False)
    print("collected", len(items), file=sys.stderr)
    cand = prefilter(items)
    print("after prefilter", len(cand), file=sys.stderr)
    # checkpoint: one JSON line per processed listing, so a crash/restart resumes
    ckpt = base + ".done.jsonl"
    res, done = [], set()
    if os.path.exists(ckpt):
        for line in open(ckpt):
            try:
                r = json.loads(line); res.append(r); done.add(r["url"])
            except Exception:
                pass
    labels = {}
    if a.rematch and os.path.exists(a.rematch):
        for line in open(a.rematch):
            try:
                r = json.loads(line)
                if r.get("label") and not r["label"].get("error"):
                    labels[r["url"]] = r["label"]
            except Exception:
                pass
        print("reusing labels", len(labels), file=sys.stderr)
    todo = [c for c in cand if c["url"] not in done]
    print("resume: done", len(done), "todo", len(todo), file=sys.stderr)

    def safe(x):
        try:
            return process(x, a.fx, labels.get(x["url"]))
        except Exception as e:
            return dict(x, status="error", error=repr(e))

    with open(ckpt, "a") as fh, cf.ThreadPoolExecutor(a.workers) as ex:
        for i, r in enumerate(ex.map(safe, todo), 1):
            res.append(r)
            fh.write(json.dumps(r, ensure_ascii=False) + "\n"); fh.flush()
            if i % 100 == 0:
                print("processed", i, file=sys.stderr)
    json.dump(res, open(a.out, "w"), ensure_ascii=False, indent=1)
    from collections import Counter
    print("status", Counter(r["status"] for r in res), file=sys.stderr)
    hits = sorted([r for r in res if r["status"] == "ok" and r["discount"] >= a.discount], key=lambda r: -r["discount"])
    for h in hits:
        print(f"{h['discount']*100:5.1f}% | {h['price']:>9,}원 vs ref {h['ref_krw']:>9,}원 | {h['source']} | {h['title'][:60]} | {h['url']}")


if __name__ == "__main__":
    main()
