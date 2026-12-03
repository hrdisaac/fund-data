#!/usr/bin/env python3
"""
Probe 18 (read-only, 2026-12-03): the US 10-year Treasury yield for the 恒生指数 股债性价比.
On 2026-12-03 the Treasury's current-year CSV (…/daily-treasury-rates.csv/2026/all…) answered HTTP 404 twice; the relay now
runs on the saved yields (up to 2026-11-30), which are too old after about 2026-12-10. This probe tries other addresses and
compares every source with the yields already saved in data/history/ust10.json. It writes nothing.
Put it at scripts/probe_sources.py, run "Probe data sources" in the Actions tab, paste the whole log back.
"""
import json
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

BJ = timezone(timedelta(hours=8))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
NOW = datetime.now(BJ)
Y, M = NOW.year, NOW.month
PREV_M = (NOW.replace(day=1) - timedelta(days=1)).strftime("%Y%m")
TRE = "https://home.treasury.gov/resource-center/data-chart-center/interest-rates"


def get(url, ref="https://home.treasury.gov/", timeout=40, accept="*/*"):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": ref, "Accept": accept})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace")


def saved():
    try:
        return (json.load(open("data/history/ust10.json", encoding="utf-8")).get("rows")) or {}
    except Exception as e:
        print(f"(no saved yields to compare with: {type(e).__name__})")
        return {}


SAVED = saved()


def report(label, rows):
    """rows {YYYY-MM-DD: 10-year yield in %}"""
    if not rows:
        print(f"  {label}: ⚠️ answered, but no 10-year values found")
        return
    ds = sorted(rows)
    common = [d for d in ds if d in SAVED]
    diff = max((abs(rows[d] - SAVED[d]) for d in common), default=None)
    print(f"  {label}: ✅ {len(ds)} days {ds[0]}…{ds[-1]}, last {rows[ds[-1]]}%"
          + (f"; vs saved: {len(common)} common days, largest difference {diff:.3f} points" if common else "; no day in common with the saved yields"))


def treasury_csv(text):
    lines = [l for l in text.splitlines() if l.strip()]
    if not lines or "10 Yr" not in lines[0]:
        return {}
    head = [h.strip().strip('"') for h in lines[0].split(",")]
    k = head.index("10 Yr")
    out = {}
    for l in lines[1:]:
        p = [x.strip().strip('"') for x in l.split(",")]
        m = re.fullmatch(r"(\d\d)/(\d\d)/(\d{4})", p[0]) if p else None
        if m and len(p) > k and p[k] not in ("", "N/A"):
            out[f"{m.group(3)}-{m.group(1)}-{m.group(2)}"] = float(p[k])
    return out


def try_csv(label, url):
    try:
        st, text = get(url, accept="text/csv")
        print(f"  {label}: HTTP {st}, {len(text)} bytes; first line: {text.splitlines()[0][:90] if text else '--'}")
        report(label, treasury_csv(text))
    except urllib.error.HTTPError as e:
        print(f"  {label}: ❌ HTTP {e.code} {e.reason}")
    except Exception as e:
        print(f"  {label}: ❌ {type(e).__name__}: {str(e)[:140]}")
    time.sleep(1)


def main():
    print(f"Probe 18 at {NOW.strftime('%Y-%m-%d %H:%M')} Beijing; saved yields: {len(SAVED)} days, last {max(SAVED) if SAVED else '--'}\n")
    print("1) Treasury CSV, the address the relay uses (one file per year)")
    for y in (Y, Y - 1):
        try_csv(f"year {y}", f"{TRE}/daily-treasury-rates.csv/{y}/all?type=daily_treasury_yield_curve&field_tdr_date_value={y}&page&_format=csv")
    print("\n2) Treasury CSV by month (the site's other filter)")
    for ym in (f"{Y}{M:02d}", PREV_M):
        try_csv(f"month {ym}", f"{TRE}/daily-treasury-rates.csv/all/{ym}?type=daily_treasury_yield_curve&field_tdr_date_value_month={ym}&page&_format=csv")
    try_csv("all years in one file", f"{TRE}/daily-treasury-rates.csv/all/all?type=daily_treasury_yield_curve&field_tdr_date_value=all&page&_format=csv")
    print("\n3) Treasury XML feed")
    for q in (f"field_tdr_date_value={Y}", f"field_tdr_date_value_month={Y}{M:02d}"):
        label = "XML " + q.split("=")[1]
        try:
            st, text = get(f"{TRE}/pages/xml?data=daily_treasury_yield_curve&{q}", accept="application/xml")
            rows = {}
            for e in re.findall(r"<m:properties>(.*?)</m:properties>", text, re.S):
                d = re.search(r"<d:NEW_DATE[^>]*>(\d{4}-\d\d-\d\d)", e)
                v = re.search(r"<d:BC_10YEAR[^>]*>([\d.]+)<", e)
                if d and v:
                    rows[d.group(1)] = float(v.group(1))
            print(f"  {label}: HTTP {st}, {len(text)} bytes")
            report(label, rows)
        except urllib.error.HTTPError as e:
            print(f"  {label}: ❌ HTTP {e.code} {e.reason}")
        except Exception as e:
            print(f"  {label}: ❌ {type(e).__name__}: {str(e)[:140]}")
        time.sleep(1)
    print("\n4) FRED (St. Louis Fed) series DGS10")
    for label, url in (("FRED fredgraph.csv", "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10"),
                       ("FRED fredgraph.csv since 2016", "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10&cosd=2016-01-01")):
        try:
            st, text = get(url, ref="https://fred.stlouisfed.org/", accept="text/csv")
            lines = text.splitlines()
            rows = {}
            for l in lines[1:]:
                p = l.split(",")
                if len(p) == 2 and re.fullmatch(r"\d{4}-\d\d-\d\d", p[0]) and re.fullmatch(r"[\d.]+", p[1]):
                    rows[p[0]] = float(p[1])
            print(f"  {label}: HTTP {st}, {len(text)} bytes; header {lines[0][:60] if lines else '--'}")
            report(label, rows)
        except urllib.error.HTTPError as e:
            print(f"  {label}: ❌ HTTP {e.code} {e.reason}")
        except Exception as e:
            print(f"  {label}: ❌ {type(e).__name__}: {str(e)[:140]}")
        time.sleep(1)
    print("\n5) Eastmoney daily bars (codes not verified; any of them may be wrong)")
    for sid in ("171.US10Y", "171.US10YT", "100.US10Y"):
        try:
            st, text = get(f"https://push2his.eastmoney.com/api/qt/stock/kline/get?secid={sid}&ut=bd1d9ddb04089700cf9c27f6f7426281"
                           "&fields1=f1,f2,f3&fields2=f51,f52,f53&klt=101&fqt=0&beg=20160101&end=20500101&lmt=4000",
                           ref="https://quote.eastmoney.com/")
            j = json.loads(text)
            d = j.get("data") or {}
            kl = d.get("klines") or []
            rows = {}
            for line in kl:
                p = str(line).split(",")
                if len(p) >= 3 and re.fullmatch(r"\d{4}-\d\d-\d\d", p[0]):
                    try:
                        rows[p[0]] = float(p[2])
                    except ValueError:
                        pass
            print(f"  Eastmoney {sid}: HTTP {st}, name {d.get('name')!r}, {len(kl)} bars")
            if rows:
                report(f"Eastmoney {sid}", rows)
        except Exception as e:
            print(f"  Eastmoney {sid}: ❌ {type(e).__name__}: {str(e)[:140]}")
        time.sleep(1)
    print("\n" + "=" * 100 + "\nProbe 18 done. Please paste this whole log into the chat.")


if __name__ == "__main__":
    main()
