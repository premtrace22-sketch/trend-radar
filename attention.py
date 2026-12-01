#!/usr/bin/env python3
"""Trend Radar - attention probe (runs weekly on GitHub Actions).

Pulls three attention signals for every trend in probes.json and writes
data/attention.json for the Claude Trend Radar to read:

  * Wikipedia  : daily pageviews (182 days) -> six 28-day windows, acceleration
  * Wiki risers: articles whose views jumped in the last 7 days (discovery)
  * Google Trends (best effort, Google throttles cloud IPs)
  * Reddit     : subscriber counts, with a growing history in data/reddit_history.csv
                 (uses OAuth if REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET secrets exist)

Every source fails soft: an error is recorded and the rest of the run continues.
"""
import csv, datetime as dt, json, os, time, urllib.parse
from pathlib import Path

import requests

ROOT = Path(__file__).parent
DATA = ROOT / "data"
UA = "trend-radar/1.0 (https://github.com/premtrace22-sketch/trend-radar; weekly research script)"
S = requests.Session()
S.headers.update({"User-Agent": UA})
ERRORS = []
TODAY = dt.date.today()
END = TODAY - dt.timedelta(days=1)  # last complete day


def err(where, msg):
    ERRORS.append({"where": where, "error": str(msg)[:300]})


def classify(windows):
    """windows: values per 28-day window, index 0 = latest. Same rule as the GitHub probe."""
    if len(windows) < 3 or any(w is None for w in windows[:3]):
        return {"verdict": "insufficient data", "vs_base": None, "mom": None, "prev_mom": None}
    s0, s1, s2 = windows[:3]
    base_vals = [w for w in windows[2:] if w is not None]
    base = sum(base_vals) / len(base_vals) if base_vals else 0
    vs_base = s0 / base - 1 if base else None
    mom = s0 / s1 - 1 if s1 else None
    prev = s1 / s2 - 1 if s2 else None
    if vs_base is None:
        v = "new (no baseline)" if s0 else "insufficient data"
    elif vs_base > 0.3 and mom is not None and mom > 0.1 and prev is not None and prev > 0:
        v = "accelerating"
    elif vs_base > 0.3 and mom is not None and mom > -0.1:
        v = "rising"
    elif vs_base > 0.3:
        v = "peaking"
    elif s0 < s1 < s2 and vs_base < 0:
        v = "decelerating"
    elif vs_base < -0.25:
        v = "fading"
    else:
        v = "steady"
    r = lambda x: None if x is None else round(x, 3)
    return {"verdict": v, "vs_base": r(vs_base), "mom": r(mom), "prev_mom": r(prev)}


# ---------------------------------------------------------------- Wikipedia
def wiki_article(title, project="en.wikipedia"):
    start = END - dt.timedelta(days=6 * 28 - 1)
    url = ("https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/"
           f"{project}/all-access/user/{urllib.parse.quote(title, safe='')}/daily/"
           f"{start:%Y%m%d}00/{END:%Y%m%d}00")
    r = S.get(url, timeout=30)
    if r.status_code == 404:
        return {"status": "not_found"}
    r.raise_for_status()
    days = {it["timestamp"][:8]: it["views"] for it in r.json().get("items", [])}
    series = []
    for i in range(6 * 28):
        d = END - dt.timedelta(days=i)
        series.append(days.get(f"{d:%Y%m%d}", 0))  # index 0 = latest day
    windows = [sum(series[k * 28:(k + 1) * 28]) for k in range(6)]
    weekly = [sum(series[k * 7:(k + 1) * 7]) for k in range(8)]
    out = {"status": "ok", "windows_28d": windows, "weekly_last8": weekly,
           "last7_vs_prev4w": round(weekly[0] / (sum(weekly[1:5]) / 4) - 1, 3) if sum(weekly[1:5]) else None}
    out.update(classify(windows))
    return out


def wiki_risers(days_recent=7, days_base=28, keep=50):
    """Articles from the daily top-1000 lists whose last-7-day views jump vs the prior 28 days."""
    skip = ("Main_Page", "Special:", "Wikipedia:", "Portal:", "File:", "Help:", "Category:", "Template:", "Talk:", "User:")
    recent, base = {}, {}
    for i in range(days_recent + days_base):
        d = END - dt.timedelta(days=i)
        url = f"https://wikimedia.org/api/rest_v1/metrics/pageviews/top/en.wikipedia/all-access/{d:%Y/%m/%d}"
        try:
            r = S.get(url, timeout=30)
            r.raise_for_status()
            arts = r.json()["items"][0]["articles"]
        except Exception as e:
            err(f"wiki_top {d}", e)
            continue
        bucket = recent if i < days_recent else base
        for a in arts:
            t = a["article"]
            if t.startswith(skip) or t == "-":
                continue
            bucket[t] = bucket.get(t, 0) + a["views"]
        time.sleep(0.2)
    rows = []
    for t, v in recent.items():
        b = base.get(t, 0) / (days_base / 7)  # average week in the base period (0 if never in top 1000)
        rows.append({"article": t, "views_7d": v, "avg_week_prior": round(b),
                     "ratio": None if b == 0 else round(v / b, 2), "new_in_top": b == 0})
    rows.sort(key=lambda x: (x["ratio"] is None, -(x["ratio"] or 0), -x["views_7d"]))
    # new entrants first (no prior presence), then biggest ratios; keep material volumes only
    new = sorted([x for x in rows if x["new_in_top"] and x["views_7d"] >= 150_000], key=lambda x: -x["views_7d"])[:keep // 2]
    jump = [x for x in rows if not x["new_in_top"] and (x["ratio"] or 0) >= 2.5][:keep // 2]
    return {"new_entrants": new, "biggest_jumps": jump}


# ---------------------------------------------------------------- Google Trends
def google_trends(keywords):
    out = {}
    try:
        from pytrends.request import TrendReq
    except Exception as e:
        err("pytrends import", e)
        return out
    try:
        py = TrendReq(hl="en-US", tz=0, timeout=(10, 30))  # retries=0: pytrends' Retry args break on urllib3 2.x
    except Exception as e:
        err("pytrends init", e)
        return out
    for kw in keywords:
        try:
            df = None
            for attempt in range(2):
                try:
                    py.build_payload([kw], timeframe="today 12-m")
                    df = py.interest_over_time()
                    break
                except Exception as e:
                    if attempt == 0 and "429" in str(e):
                        time.sleep(45)
                        continue
                    raise
            if df is None or df.empty:
                out[kw] = {"status": "empty"}
                continue
            s = [int(x) for x in df[kw].tolist()]  # weekly, oldest first, 0-100 scale
            last4 = sum(s[-4:]) / 4
            prev12 = sum(s[-16:-4]) / 12 if len(s) >= 16 else None
            out[kw] = {"status": "ok", "weekly_last12": s[-12:], "last4_avg": round(last4, 1),
                       "prev12_avg": None if prev12 is None else round(prev12, 1),
                       "last4_vs_prev12": None if not prev12 else round(last4 / prev12 - 1, 3),
                       "pct_of_12m_peak": round(last4 / max(s) * 100) if max(s) else None}
        except Exception as e:
            out[kw] = {"status": "error"}
            err(f"trends {kw}", e)
        time.sleep(8)
    return out


# ---------------------------------------------------------------- Reddit
def reddit_token():
    cid, sec = os.getenv("REDDIT_CLIENT_ID"), os.getenv("REDDIT_CLIENT_SECRET")
    if not (cid and sec):
        return None
    try:
        r = S.post("https://www.reddit.com/api/v1/access_token", auth=(cid, sec),
                   data={"grant_type": "client_credentials"}, timeout=30)
        r.raise_for_status()
        return r.json()["access_token"]
    except Exception as e:
        err("reddit oauth", e)
        return None


def reddit(subs):
    tok = reddit_token()
    hist_path = DATA / "reddit_history.csv"
    hist = []
    if hist_path.exists():
        with hist_path.open() as f:
            hist = list(csv.DictReader(f))
    out = {}
    for sub in subs:
        try:
            if tok:
                r = S.get(f"https://oauth.reddit.com/r/{sub}/about", timeout=30,
                          headers={"Authorization": f"bearer {tok}", "User-Agent": UA})
            else:
                for host in ("www.reddit.com", "old.reddit.com", "api.reddit.com"):
                    path = f"/r/{sub}/about" + ("" if host == "api.reddit.com" else ".json")
                    r = S.get(f"https://{host}{path}", timeout=30)
                    if r.status_code != 403:
                        break
            if r.status_code in (403, 404):
                out[sub] = {"status": f"http_{r.status_code}"}
                if r.status_code == 403:
                    err(f"reddit {sub}", "403 (blocked or private)")
                continue
            r.raise_for_status()
            d = r.json().get("data", {})
            n = d.get("subscribers")
            out[sub] = {"status": "ok", "subscribers": n}
            hist.append({"date": TODAY.isoformat(), "sub": sub, "subscribers": n})
            past = sorted([h for h in hist if h["sub"] == sub and h["date"] < TODAY.isoformat()],
                          key=lambda h: h["date"])
            if past and n:
                p = past[-1]
                days = (TODAY - dt.date.fromisoformat(p["date"])).days or 1
                pn = int(p["subscribers"])
                out[sub].update({"prev_date": p["date"], "prev_subscribers": pn,
                                 "growth_per_week_pct": round(((n / pn) ** (7 / days) - 1) * 100, 2) if pn else None})
        except Exception as e:
            out[sub] = {"status": "error"}
            err(f"reddit {sub}", e)
        time.sleep(1.5)
    # keep one row per (date, sub)
    seen, dedup = set(), []
    for h in hist:
        k = (h["date"], h["sub"])
        if k not in seen:
            seen.add(k)
            dedup.append(h)
    with hist_path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["date", "sub", "subscribers"])
        w.writeheader()
        w.writerows(dedup)
    return out


def main():
    DATA.mkdir(exist_ok=True)
    probes = json.loads((ROOT / "probes.json").read_text())["trends"]
    wiki_titles = sorted({t for p in probes for t in p.get("wiki", [])})
    kws = sorted({k for p in probes for k in p.get("trends", [])})
    subs = sorted({s for p in probes for s in p.get("reddit", [])})

    wiki = {}
    for t in wiki_titles:
        try:
            wiki[t] = wiki_article(t)
        except Exception as e:
            wiki[t] = {"status": "error"}
            err(f"wiki {t}", e)
        time.sleep(0.2)

    try:
        risers = wiki_risers()
    except Exception as e:
        risers = {}
        err("wiki_risers", e)

    trends = google_trends(kws)
    red = reddit(subs)

    by_trend = {p["id"]: {"wiki": {t: wiki.get(t) for t in p.get("wiki", [])},
                          "trends": {k: trends.get(k) for k in p.get("trends", [])},
                          "reddit": {s: red.get(s) for s in p.get("reddit", [])}} for p in probes}
    out = {"as_of": END.isoformat(), "generated_utc": dt.datetime.utcnow().isoformat(timespec="seconds") + "Z",
           "notes": {"wiki": "windows_28d index 0 = latest 28 days; vs_base = latest window vs mean of windows 3-6",
                     "trends": "Google Trends 0-100 weekly, worldwide, 12 months; best effort",
                     "reddit": "subscribers; growth needs at least two weekly runs"},
           "by_trend": by_trend, "wiki_risers": risers, "errors": ERRORS}
    (DATA / "attention.json").write_text(json.dumps(out, ensure_ascii=False, indent=1))
    ok = lambda d: sum(1 for v in d.values() if v and v.get("status") == "ok")
    print(f"wiki ok {ok(wiki)}/{len(wiki)} | trends ok {ok(trends)}/{len(kws)} | reddit ok {ok(red)}/{len(subs)} | errors {len(ERRORS)}")


if __name__ == "__main__":
    main()
