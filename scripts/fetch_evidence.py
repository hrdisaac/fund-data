#!/usr/bin/env python3
"""
Evidence for the signal monitor (handoff §8.11 / 8.12, 第二期). Standard library only; runs weekly in GitHub Actions.

For every index of the signal monitor, over its whole history and using only what was known on each day:
  1. rule comparison: ① always invested  ② 20/51 only  ③ 20/51 + trend filter  ④ plans v1, v2, v3 (+ v3 with the weekly
     MACD filter), simulated with real 场外 fund costs (execution at the next day's close; 申购 0.12 %; 赎回 < 7 days 1.5 %,
     < 1 year 0.5 %, then 0; idle cash at the money-market yield; 港股: only on days both markets are open, redemption
     proceeds idle for 10 days)
  2. event studies: every event, swing signal, regime entry, v3 tier and plain-language level → 20 / 60 / 120 day results
     against \"any day of the same index\"
  3. five grades (§8.12), pooled over all indices
  4. extra checks (Round 41): weekly MACD, time from a crash's top to its bottom, Fibonacci retracements, Kelly sizing
Output: data/evidence.json (grades, comparisons, extra checks) and data/evidence/<code>.json (weekly equity curves).
Rules are frozen (§8.18): nothing here changes a signal; it only measures them.
"""
import bisect
import datetime as _dt
import json
import math
import os
import re
import statistics
import sys
import time
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_market as fm          # noqa: E402
import fetch_signals as fs         # noqa: E402

EVIDENCE_VERSION = "v1.5.3"
# v1.5.2: 40 minutes (was 25; on 2026-12-03 slow sources used 20 of them before the first index was computed)
TIME_BUDGET = float(os.environ.get("EVIDENCE_TIME_BUDGET", 40 * 60))
MAX_MISSING = 5                               # v1.5.2: more pooled indices missing than last week → last week's evidence kept
FUND_ONLY_LOAD_SHARE = 0.4                    # fund-only indices are loaded only while ≥ 60 % of the budget is left
# v1.5.3: price / valuation histories kept in data/history/evidence_px (Actions cache). Each week only the last PX_RECENT_DAYS
# are downloaded (checked against the saved closes); a full download every PX_FULL_EVERY days or when they disagree; a
# source that fails is replaced by the saved history if its last day is at most PX_MAX_AGE days old. On 2026-12-03/04 the
# full downloads of ~50 histories took 17–20 minutes and Eastmoney failed for 创业板指 and the Hong Kong indices.
PX_RECENT_DAYS, PX_FULL_EVERY, PX_MAX_AGE, PX_TOL = 120, 28, 10, 2e-4
_PX_STATS = {"recent": 0, "full": 0, "saved": 0}
STARTED = time.monotonic()

# ---- costs (§8.11; cash yield 1.0 % per the user on 2026-11-19)
BUY_FEE = 0.0012
REDEEM = [(7, 0.015), (365, 0.005)]          # held < 7 days 1.5 %, < 365 days 0.5 %, else 0
CASH_YIELD = 0.010                            # v1.4's constant; v1.5: only the fallback when no 余额宝 history is available
# v1.5 (§0.2d-2): idle cash earns 余额宝 000198's 七日年化 of the previous day (published daily since 2013-05-30);
# before that a constant (§0.2c-1, proposed 2.5 % a year)
CASH_BEFORE = 0.025
YEB_URL = "https://fund.eastmoney.com/pingzhongdata/000198.js"
YEB_FIRST_LATEST = "2013-07-01"              # a real history starts by then; a shorter one is not used
CASH_RATE = CASH_YIELD                        # float, or a function date → annual rate (set by main())
CASH_INFO = {"source": "fixed", "rate": CASH_YIELD}
HK_SETTLE_DAYS = 10                           # 港股 QDII redemption proceeds arrive after ~T+7–10: no interest meanwhile
MIN_TRADE = 0.005                             # ignore weight drift below 0.5 % of the portfolio
ROUND_TRIP = BUY_FEE + 0.005                  # cost charged to an event's 60-day result for grading (§8.12)

# C 类份额 (agreed 2026-11-19): no purchase fee, no redemption fee after 7 days, a sales service fee on the holding
C_SERVICE_FEE = 0.003                         # 0.3 % a year, accrued daily
C_REDEEM = [(7, 0.015)]
ETF_FEE = 0.0003                              # 场内 ETF: commission on buying and on selling, no holding-period fees
# groups fixed in advance (agreed 2026-11-19; industries by the valuation-basis table, i.e. by their economics)
GROUPS = ["宽基", "港股", "周期与金融", "稳定与成长", "其他行业"]

HORIZONS = (20, 60, 120)
# price-only part over the whole price history (v1.2, agreed 2026-11-19): rules and events that need no valuation
LONG_STRATEGIES = ["always", "cross", "cross_trend"]
LONG_EVENTS = ["金叉", "死叉", "回踩", "发散向上", "发散向下", "周线绿柱缩短过半", "周线翻红"]       # + ART_EVENTS (below)
SPLIT = "2016-01-01"                          # the two periods of §8.11
STRATEGIES = ["always", "cross", "cross_trend", "v1", "v2", "v3", "v3_weekly", "v4"]
STRATEGY_NAMES = {"always": "一直满仓", "cross": "仅 20/51", "cross_trend": "20/51 + 趋势过滤", "v1": "仓位计划 v1",
                  "v2": "仓位计划 v2", "v3": "仓位计划 v3", "v3_weekly": "v3 + 周线 MACD 过滤", "v4": "候选 v4（纸面跟踪）"}
# candidate v4 (written 2026-11-19, BEFORE any forward data): judged only on days from TRACK_START on; its backtest over the
# history is shown for reference only (that history has been looked at twice)
# v1.5 (§0.2d-1): CSI total-return indices (dividends reinvested). Returns of simulations and event studies use them; every
# signal is still computed on the price index; the price-index results stay alongside for comparison
TR_CODES = {"000300": "H00300", "000905": "H00905", "000852": "H00852", "000985": "H00985", "000016": "H00016",
            "000922": "H00922", "000906": "H00906", "000932": "H00932"}
TR_MIN_COVER = 0.95                           # share of the price days (from the TR index's first day) that it must cover
TR_MAX_JUMPS = 5                              # days where TR and price moved > 2 % apart: more than this = misaligned data
MAX_FUND_INDICES = 30                         # funds_map.json add_indices evaluated for the fund backtests (not pooled)
TRACK_START = "2026-11-19"
PAPER = ["always", "v3", "v4"]
# the article's moving-average claims (2026-11-19), tested as written; pre-registered expectation: the first four no better
# than any day, the last one worse ("反弹陷阱")
ART_EVENTS = ["文章:5/10/20/60 多头排列", "文章:回踩 20 日线不破", "文章:回踩 60 日线不破", "文章:60 日线走平后拐头向上", "文章:下跌中 5 日上穿 10 日"]
LONG_EVENTS = LONG_EVENTS + ART_EVENTS

# events with a direction (+1 buy-type, −1 sell-type); regime 震荡 is reported without a grade
BUY_EVENTS = ["金叉", "回踩", "发散向上", "B1", "B2", "B3", "周线绿柱缩短过半", "周线翻红"]
SELL_EVENTS = ["死叉", "发散向下", "S1", "S2", "S3"]
REGIME_DIR = {"牛市初期": 1, "牛市中期": 1, "底部反转初期": 1, "熊市末期 / 筑底": 1, "过热 / 牛市末期": -1, "熊市": -1, "震荡": 0}
V3_TIERS = {"初步止跌": 1, "止跌加强": 1, "趋势确认": 1, "初步转弱": -1, "转弱加强": -1, "趋势破坏": -1, "安全阀": -1}
LEVEL_DIR = {"buy3": 1, "buy2": 1, "buy1": 1, "sell1": -1, "sell2": -1, "sell3": -1}


def log(msg):
    print(msg, flush=True)


def time_left():
    return TIME_BUDGET - (time.monotonic() - STARTED)


# ====================================================================== simulation (pure)

def redeem_rate(held_days, table=None):
    for limit, rate in (table or REDEEM):
        if held_days < limit:
            return rate
    return 0.0


def simulate(dates, closes, decisions, exec_ok, start, hk=False, cash_yield=None, share="A"):
    """decisions[i]: target weight 0..1 decided at the close of day i (None = no new decision).
    Execution at the close of the first later day with exec_ok; the latest pending decision wins.
    share "A": purchase fee, redemption 1.5 % / 0.5 % / 0; "C": no purchase fee, 1.5 % only within 7 days, 0.3 % a year
    sales service fee on the holding. Returns dict(value[], weight[], trades, fees) from day `start` (value 1.0 there)."""
    if cash_yield is None:
        cash_yield = CASH_RATE
    rate_of = cash_yield if callable(cash_yield) else (lambda d, y=cash_yield: y)
    buy_fee = BUY_FEE if share == "A" else ETF_FEE if share == "E" else 0.0
    table = REDEEM if share == "A" else [(10 ** 9, ETF_FEE)] if share == "E" else C_REDEEM
    n = len(dates)
    lots, cash, pending = [], 1.0, []            # lots: [buy date, units]; pending: [release date, amount]
    value, weight = [None] * n, [None] * n
    want, trades, fees = None, 0, 0.0
    value[start], weight[start] = 1.0, 0.0
    if decisions[start] is not None:
        want = decisions[start]
    for j in range(start + 1, n):
        d0, d1 = fm.d_of(dates[j - 1]), fm.d_of(dates[j])
        cash *= (1 + rate_of(dates[j - 1])) ** ((d1 - d0).days / 365.0)        # the rate known on the previous day
        if share == "C" and lots:                       # sales service fee, taken from the holding day by day
            keep = 1 - C_SERVICE_FEE * (d1 - d0).days / 365.0
            fees += sum(u for _, u in lots) * closes[j - 1] * (1 - keep)
            for lot in lots:
                lot[1] *= keep
        if pending:
            keep = []
            for rel, amt in pending:
                if rel <= d1:
                    cash += amt
                else:
                    keep.append((rel, amt))
            pending = keep
        p = closes[j]
        units = sum(u for _, u in lots)
        total = units * p + cash + sum(a for _, a in pending)
        if want is not None and exec_ok[j]:
            diff = want * total - units * p
            if diff >= MIN_TRADE * total and cash > 1e-12:
                amount = min(diff, cash)
                net = amount / (1 + buy_fee)
                fees += amount - net
                lots.append([d1, net / p])
                cash -= amount
                trades += 1
            elif diff <= -MIN_TRADE * total and units > 0:
                to_sell = min(-diff / p, units)
                proceeds = 0.0
                while to_sell > 1e-15 and lots:
                    bd, u = lots[0]
                    take = min(u, to_sell)
                    gross = take * p
                    fee = gross * redeem_rate((d1 - bd).days, table)
                    fees += fee
                    proceeds += gross - fee
                    to_sell -= take
                    if take >= u - 1e-15:
                        lots.pop(0)
                    else:
                        lots[0][1] = u - take
                if hk:
                    pending.append((d1 + timedelta(days=HK_SETTLE_DAYS), proceeds))
                else:
                    cash += proceeds
                trades += 1
            want = None
        if decisions[j] is not None:
            want = decisions[j]
        units = sum(u for _, u in lots)
        total = units * p + cash + sum(a for _, a in pending)
        value[j] = total
        weight[j] = units * p / total if total > 0 else 0.0
    return {"value": value, "weight": weight, "trades": trades, "fees": fees}


def metrics(dates, sim, start):
    v = sim["value"]
    vals = [(dates[j], v[j]) for j in range(start, len(dates)) if v[j] is not None]
    if len(vals) < 2:
        return None
    years = (fm.d_of(vals[-1][0]) - fm.d_of(vals[0][0])).days / 365.25
    cagr = (vals[-1][1] / vals[0][1]) ** (1 / years) - 1 if years > 0 else 0.0
    peak, mdd = vals[0][1], 0.0
    for _, x in vals:
        peak = max(peak, x)
        mdd = min(mdd, x / peak - 1)
    by_year = {}
    for d, x in vals:
        by_year[d[:4]] = x
    ys = sorted(by_year)
    worst, prev = None, vals[0][1]
    for y in ys:
        days = sum(1 for d, _ in vals if d[:4] == y)
        r = by_year[y] / prev - 1
        if days >= 120:
            worst = r if worst is None else min(worst, r)
        prev = by_year[y]
    w = [sim["weight"][j] for j in range(start, len(dates)) if sim["weight"][j] is not None]
    return {"cagr": round(cagr * 100, 2), "mdd": round(mdd * 100, 2), "worst_year": None if worst is None else round(worst * 100, 2),
            "trades": sim["trades"], "trades_per_year": round(sim["trades"] / years, 2) if years > 0 else None,
            "avg_weight": round(sum(w) / len(w) * 100, 1), "fees_per_year": round(sim["fees"] / years * 100, 3) if years > 0 else None,
            "years": round(years, 1), "from": vals[0][0], "to": vals[-1][0]}


# ====================================================================== decisions of the rule sets

def changes_only(ws, start):
    """A decision only on the days the target changes (and on the first day): the position is NOT rebalanced back to the
    target every day as prices move — you act only when the plan changes (v1 rebalanced daily: 30+ trades a year)."""
    out, prev = [None] * len(ws), None
    for i in range(start, len(ws)):
        w = ws[i]
        if w is not None and (prev is None or w != prev):
            out[i] = w
            prev = w
    return out


def cross_decisions(A, n, trend_filter):
    out, state = [None] * n, None
    for i in range(n):
        tr = A["trend"][i]
        for ev in A["events"][i]:
            if ev == "金叉" and (not trend_filter or tr in ("上升", "转折")):
                state = 1.0
            elif ev == "死叉" and (not trend_filter or tr in ("下降", "转折")):
                state = 0.0
        if state is not None:
            out[i] = state
    return out


def weekly_macd(dates, closes):
    """Weekly MACD (12, 26, 9 on the last close of each ISO week). Returns (events {day index: [names]}, ok[] for the
    v3 filter: True on days whose latest completed week shows a shrinking green bar (≥ half of its trough) or a red bar)."""
    n = len(dates)
    last_of_week, order = {}, []
    for i, d in enumerate(dates):
        y, w, _ = fm.d_of(d).isocalendar()
        if (y, w) not in last_of_week:
            order.append((y, w))
        last_of_week[(y, w)] = i
    idx = [last_of_week[k] for k in order]
    wc = [closes[i] for i in idx]
    e12, e26 = fs.ema(wc, 12), fs.ema(wc, 26)
    dif = [a - b for a, b in zip(e12, e26)]
    dea = fs.ema(dif, 9)
    bar = [2 * (a - b) for a, b in zip(dif, dea)]
    events, good = {}, [False] * len(idx)
    trough, armed = None, False
    for k in range(len(idx)):
        if k < 26:
            continue
        if bar[k] < 0:
            trough = bar[k] if trough is None else min(trough, bar[k])
            if k >= 3 and bar[k] > bar[k - 1] > bar[k - 2] > bar[k - 3] and bar[k] >= 0.5 * trough:
                good[k] = True
                if not armed:
                    events.setdefault(idx[k], []).append("周线绿柱缩短过半")
                    armed = True
        else:
            good[k] = True
            if trough is not None and bar[k - 1] < 0:
                events.setdefault(idx[k], []).append("周线翻红")
            trough, armed = None, False
    ok = [False] * n
    k = -1
    for i in range(n):
        while k + 1 < len(idx) and idx[k + 1] <= i:
            k += 1
        ok[i] = k >= 0 and good[k]                       # the latest week completed on or before day i
    return events, ok


def plan_v4(T_raw, zone, over, regime, swing):
    """Candidate v4 (2026-11-19): only the signals with evidence decide the timing.
    Target = plan v2's (valuation, trend term, 过热, events); move only when ≥ 10 points away (ACT_MIN), then:
      add — the whole gap, unless the market is in the 熊市 state (close < MA250, MA250 down, MA120 < MA250);
      reduce — the whole gap when in the 熊市 state or after an S3 trend break within the last 20 trading days;
      otherwise hold; safety valve: 极高估 and 过热 → −10 once per episode."""
    n = len(T_raw)
    held, action = [None] * n, [0] * n
    H, valve = None, False
    for i in range(n):
        T = T_raw[i]
        if T is None:
            H, valve = None, False
            continue
        if H is None:
            H = fs.round5(T)
            held[i] = H
            continue
        gap = T - H
        if abs(gap) < fs.ACT_MIN:
            valve = False
            held[i] = H
            continue
        step = 0
        if gap > 0:
            if regime[i] != "熊市":
                step = fs.round5(T) - H
        else:
            s3 = any("S3" in swing[j] for j in range(max(0, i - 19), i + 1))
            if regime[i] == "熊市" or s3:
                step = fs.round5(T) - H
            elif zone[i] == 4 and over[i] and not valve:
                step = max(-10, fs.round5(T) - H)
                valve = step < 0
        if step:
            action[i], H = step, H + step
        held[i] = H
    return {"held": held, "action": action}


def article_days(closes, kf):
    """The article's claims as exact conditions (MA5/10/20/60 on closes; "rising" = higher than 5 days ago, or for the
    20/60-day lines than 20 days ago; "站稳" = 3 closes in a row above; "走平" = 20-day change within ±0.5 % × k)."""
    n = len(closes)
    m5, m10, m20, m60 = (fs.moving_average(closes, k) for k in (5, 10, 20, 60))
    def up(m, i, d):
        return i >= d and m[i] is not None and m[i - d] is not None and m[i] > m[i - d]
    def sl60(i):
        return None if i < 20 or m60[i] is None or m60[i - 20] is None else (m60[i] / m60[i - 20] - 1) * 100
    bull = [i >= 80 and None not in (m5[i], m10[i], m20[i], m60[i]) and m5[i] > m10[i] > m20[i] > m60[i]
            and all(up(m, i, 5) for m in (m5, m10, m20, m60)) for i in range(n)]
    ev = {k: [] for k in ART_EVENTS}
    last_turn = -10 ** 9
    for i in range(81, n):
        if bull[i] and not bull[i - 1]:
            ev["文章:5/10/20/60 多头排列"].append(i)
        trend_up = m20[i] > m60[i] and up(m20, i, 20) and up(m60, i, 20)
        for key, m in (("文章:回踩 20 日线不破", m20), ("文章:回踩 60 日线不破", m60)):
            touch = m[i] <= closes[i] <= m[i] * 1.01
            prev_touch = m[i - 1] <= closes[i - 1] <= m[i - 1] * 1.01
            above = any(closes[j] >= m[j] * 1.03 for j in range(i - 10, i))
            if trend_up and touch and not prev_touch and above:
                ev[key].append(i)
        s = sl60(i)
        if s is not None and s > 0.5 * kf[i] and all(closes[j] > m60[j] for j in (i, i - 1, i - 2)) and i - last_turn >= 60:
            flats = sum(1 for j in range(i - 20, i) if sl60(j) is not None and abs(sl60(j)) <= 0.5 * kf[j])
            if flats >= 15:
                ev["文章:60 日线走平后拐头向上"].append(i)
                last_turn = i
        if m5[i] > m10[i] and m5[i - 1] <= m10[i - 1] and m60[i] < m60[i - 20]:
            ev["文章:下跌中 5 日上穿 10 日"].append(i)
    return ev


# ====================================================================== event studies

def next_exec(exec_ok, i):
    for j in range(i + 1, len(exec_ok)):
        if exec_ok[j]:
            return j
    return None


def study(closes, dates, exec_ok, days, direction, h):
    """days: signal days. Entry at the next exec day's close. Returns per-event rows (date, entry, r, adverse) and
    the independent subset (no overlap within h days)."""
    rows, last = [], -10 ** 9
    for i in days:
        e = next_exec(exec_ok, i)
        if e is None or e + h >= len(closes):
            continue
        r = closes[e + h] / closes[e] - 1
        path = closes[e:e + h + 1]
        adverse = (min(path) / closes[e] - 1) if direction > 0 else (max(path) / closes[e] - 1)
        rows.append({"i": i, "e": e, "date": dates[i], "r": r, "adv": adverse, "indep": e - last >= h})
        if e - last >= h:
            last = e
    return rows


def summarize(rows, direction, base):
    """rows of one signal (independent only) → stats; directional: buy wins when r > 0, sell wins when r < 0."""
    if not rows:
        return {"n": 0}
    dr = [direction * x["r"] for x in rows]
    wins = [x for x in dr if x > 0]
    losses = [-x for x in dr if x < 0]
    out = {"n": len(rows), "n_pre": sum(1 for x in rows if x["date"] < SPLIT), "n_post": sum(1 for x in rows if x["date"] >= SPLIT),
           "win": round(100 * len(wins) / len(dr), 1), "median": round(100 * statistics.median(dr), 2),
           "mean": round(100 * sum(dr) / len(dr), 2),
           "payoff": round((sum(wins) / len(wins)) / (sum(losses) / len(losses)), 2) if wins and losses else None,
           "worst_adverse": round(100 * (min(x["adv"] for x in rows) if direction > 0 else max(x["adv"] for x in rows)), 2),
           "base_win": base["win"], "base_median": base["median"]}
    pre = [direction * x["r"] for x in rows if x["date"] < SPLIT]
    post = [direction * x["r"] for x in rows if x["date"] >= SPLIT]
    out["win_pre"] = round(100 * sum(1 for x in pre if x > 0) / len(pre), 1) if pre else None
    out["win_post"] = round(100 * sum(1 for x in post if x > 0) / len(post), 1) if post else None
    return out


def baseline(closes, exec_ok, start, direction, h):
    rs = []
    for i in range(start, len(closes)):
        e = next_exec(exec_ok, i)
        if e is None or e + h >= len(closes):
            break
        rs.append(direction * (closes[e + h] / closes[e] - 1))
    if not rs:
        return {"win": None, "median": None, "n": 0}
    return {"win": round(100 * sum(1 for x in rs if x > 0) / len(rs), 1), "median": round(100 * statistics.median(rs), 2), "n": len(rs)}


def signal_days(A, wk_events, n):
    """{signal name: (direction, [day indices])} for one index."""
    sig = {}
    def add(name, d, i):
        sig.setdefault(name, (d, []))[1].append(i)
    for i in range(n):
        for ev in A["events"][i]:
            if ev in BUY_EVENTS:
                add(ev, 1, i)
            elif ev in SELL_EVENTS:
                add(ev, -1, i)
        for s in A["swing"][i]:
            add(s, 1 if s[0] == "B" else -1, i)
        rg = A["regime"][i]
        if rg and (i == 0 or A["regime"][i - 1] != rg) and REGIME_DIR.get(rg):
            add("状态:" + rg, REGIME_DIR[rg], i)
        for c in A["v3"]["cause"][i]:
            for t, d in V3_TIERS.items():
                if t in c:
                    add("v3:" + t, d, i)
        lv = A["level"][i]
        if lv in LEVEL_DIR:
            add("明白话:" + fs.LEVELS[lv][1], LEVEL_DIR[lv], i)
        for ev in wk_events.get(i, []):
            add(ev, 1, i)
    return sig


# ====================================================================== grading (§8.12)

def grade(pooled, share_ok):
    """pooled: summary over all indices' independent events at 60 days (with costs in `median_net`).
    share_ok: fraction of indices (with ≥ 3 events) where win > base and median > base median."""
    n, pre, post = pooled.get("n", 0), pooled.get("n_pre", 0), pooled.get("n_post", 0)
    checks = []
    if n < 10 or pre < 5 or post < 5:
        return "样本不足", [f"独立事件 {n} 次（2016 前 {pre}，后 {post}）"]
    win, bw = pooled["win"], pooled["base_win"]
    med_gap = pooled["median_net"] - pooled["base_median"]
    dpre = None if pooled["win_pre"] is None else pooled["win_pre"] - pooled["base_win_pre"]
    dpost = None if pooled["win_post"] is None else pooled["win_post"] - pooled["base_win_post"]
    same_dir = dpre is not None and dpost is not None and (dpre > 0) == (dpost > 0)
    crit = [("独立事件 ≥ 20、两段各 ≥ 8", n >= 20 and pre >= 8 and post >= 8, f"{n} 次（{pre} / {post}）"),
            ("胜率 ≥ 65 % 且高出基准 ≥ 10 个百分点", win >= 65 and win - bw >= 10, f"胜率 {win}%（基准 {bw}%）"),
            ("中位收益（扣费）高出基准 ≥ 2 %", med_gap >= 2, f"中位 {pooled['median_net']:+.2f}%（基准 {pooled['base_median']:+.2f}%）"),
            ("盈亏比 ≥ 1.0", (pooled.get("payoff") or 0) >= 1.0, f"盈亏比 {pooled.get('payoff')}"),
            ("2016 前后方向一致", same_dir, f"胜率差 {dpre if dpre is None else round(dpre, 1)} / {dpost if dpost is None else round(dpost, 1)}"),
            ("≥ 60 % 的指数达标", share_ok >= 0.6, f"{round(share_ok * 100)}% 的指数")]
    checks = [f"{'✓' if ok else '✗'} {name}：{val}" for name, ok, val in crit]
    if all(ok for _, ok, _ in crit):
        return "已验证", checks
    if (not same_dir) or share_ok < 0.4 or win < bw - 5:
        return "不稳定 / 反效果", checks
    if abs(win - bw) <= 5 or med_gap < 1:
        return "无优势", checks
    if win > bw and med_gap > 0:
        return "有倾向", checks
    return "无优势", checks


def group_grade(pooled_grade, gg, checks):
    """A group's 已验证 counts only if the result over all indices points the same way (已验证 or 有倾向)."""
    if gg == "已验证" and pooled_grade not in ("已验证", "有倾向"):
        return "有倾向", checks + [f"✗ 只在这一组成立（合并结果：{pooled_grade}）"]
    return gg, checks


def pool(per_index, name, h=60, codes=None, part=None):
    """Pool the independent events of one signal over all indices, or over `codes` (each event keeps its own baseline).
    part="long": the price-only, whole-history results."""
    rows = []
    per_index = {c: (R[part] if part else R) for c, R in per_index.items() if codes is None or c in codes}
    for code, R in per_index.items():
        x = R["events"].get(name)
        if not x:
            continue
        d, evs, base = x["dir"], x["rows"][h], R["base"][x["dir"]][h]
        for e in evs:
            if e["indep"]:
                rows.append((code, d, e, base))
    if not rows:
        return {"n": 0}, 0.0
    out = pooled_stats(rows)
    ok = tot = 0
    for code, R in per_index.items():
        x = R["events"].get(name)
        if not x:
            continue
        st = x["stats"][h]
        if st.get("n", 0) >= 3:
            tot += 1
            ok += st["win"] > st["base_win"] and st["median"] > st["base_median"]
    return out, (ok / tot if tot else 0.0)


def pooled_stats(rows):
    """rows [(code, direction, event row {date, r, …}, baseline {win, median})] → the pooled statistics used for grading."""
    d = rows[0][1]
    dr = [d * e["r"] for _, _, e, _ in rows]
    wins, losses = [x for x in dr if x > 0], [-x for x in dr if x < 0]
    pre = [(dd * e["r"], b) for _, dd, e, b in rows if e["date"] < SPLIT]
    post = [(dd * e["r"], b) for _, dd, e, b in rows if e["date"] >= SPLIT]
    meanb = lambda xs, k: round(sum(b[k] for _, b in xs) / len(xs), 1) if xs else None
    out = {"n": len(dr), "n_pre": len(pre), "n_post": len(post), "dir": d,
           "win": round(100 * len(wins) / len(dr), 1), "median": round(100 * statistics.median(dr), 2),
           "median_net": round(100 * (statistics.median(dr) - ROUND_TRIP), 2),
           "payoff": round((sum(wins) / len(wins)) / (sum(losses) / len(losses)), 2) if wins and losses else None,
           "base_win": round(sum(b["win"] for _, _, _, b in rows) / len(rows), 1),
           "base_median": round(sum(b["median"] for _, _, _, b in rows) / len(rows), 2),
           "win_pre": round(100 * sum(1 for x, _ in pre if x > 0) / len(pre), 1) if pre else None,
           "win_post": round(100 * sum(1 for x, _ in post if x > 0) / len(post), 1) if post else None,
           "base_win_pre": meanb(pre, "win"), "base_win_post": meanb(post, "win"), "indices": len({c for c, *_ in rows})}
    # Kelly: f = p − (1 − p) / b (on the 60-day result), half-Kelly shown as the reference
    p, b = out["win"] / 100, out["payoff"]
    out["kelly"] = round(max(0.0, p - (1 - p) / b) * 100, 1) if b else None
    out["half_kelly"] = None if out["kelly"] is None else round(out["kelly"] / 2, 1)
    return out


# ====================================================================== extra checks

def crashes(dates, closes, A, exec_ok):
    """Crash = close ≤ 75 % of the 250-day high, that high within the last 63 days. Bottom = lowest close until the
    price regains the top (or 750 days). Compares buying at +3 / +5.5 / +8 months with v3's first add after the start."""
    out, i, n = [], 250, len(closes)
    while i < n:
        w0 = i - 249
        hi_j = max(range(w0, i + 1), key=lambda j: (closes[j], j))
        if i - hi_j <= 63 and closes[i] <= 0.75 * closes[hi_j]:
            top = hi_j
            end = next((j for j in range(i, min(n, top + 750)) if closes[j] >= closes[top]), min(n, top + 750))
            bot = min(range(top, end), key=lambda j: closes[j])
            row = {"top": dates[top], "start": dates[i], "bottom": dates[bot], "drop": round((closes[bot] / closes[top] - 1) * 100, 1),
                   "months_to_bottom": round((fm.d_of(dates[bot]) - fm.d_of(dates[top])).days / 30.44, 1),
                   "recovered": end < n and closes[end] >= closes[top] if end < n else False}
            for label, months in (("m3", 3), ("m5_5", 5.5), ("m8", 8)):
                target = (fm.d_of(dates[top]) + timedelta(days=int(months * 30.44))).isoformat()
                j = bisect.bisect_left(dates, target)
                row[label] = None if j >= n else round((closes[j] / closes[bot] - 1) * 100, 1)
            v3j = next((j for j in range(i, end) if A["action"][j] > 0), None)
            row["v3_first_add"] = None if v3j is None else {"date": dates[v3j], "vs_bottom": round((closes[v3j] / closes[bot] - 1) * 100, 1)}
            out.append(row)
            i = end
        else:
            i += 1
    return out


FIB_RATIOS = (0.382, 0.5, 0.618)
FIB_CONTROL = (0.45, 0.55, 0.70)


def fib_days(dates, closes):
    """Up-moves: swing high H = the 250-day high (made today), swing low L = the lowest close of the 250 days before it,
    H ≥ 1.2 L. After a high, the first close at or below H − r (H − L) (before a new high) is an event for ratio r."""
    ev = {r: [] for r in FIB_RATIOS + FIB_CONTROL}
    n, cur, hit = len(closes), None, set()
    for i in range(250, n):
        if closes[i] >= max(closes[i - 249:i + 1]):
            lo = min(closes[max(0, i - 499):i - 249 + 1]) if i >= 499 else min(closes[:i - 249 + 1])
            lo = min(lo, min(closes[i - 249:i + 1]))
            cur = (closes[i], lo) if closes[i] >= 1.2 * lo else None
            hit = set()
            continue
        if cur:
            H, L = cur
            for r in ev:
                if r not in hit and closes[i] <= H - r * (H - L):
                    hit.add(r)
                    ev[r].append(i)
    return ev


# ====================================================================== composite conditions (v1.5; §0.7, pre-registered 2026-11-20)
# Written from the pre-registration before any result was seen. Conditions are measured, never used by the published rules.
C_HORIZONS = (20, 60, 120, 250)
FEAR_LEVEL, FEAR_REARM = 15, 20               # 极度恐惧 = A-share fear & greed < 15 on the entry day; again only 20 trading days later
FEAR_INDEX = "000985"                         # market-wide conditions are measured once per date, on 中证全指 (all A shares)
DD_YEARS = (1, 3, 5)
DD_LEVELS = (("接近", 0.8), ("超过", 1.0))
DD_MIN_PRIOR = 0.05                           # a look-back window whose largest drawdown is under 5 % gives no comparison
PAIR_DAYS = 20                                # 极度恐惧 within ±20 trading days of a drawdown condition; overlays act for 20 days
FEAR_FROM = "2010-01-01"                      # v1.5.1: the pre-registered period starts in 2010 (the data from 2008)
C_FEAR, C_FEAR_FULL = "组合:极度恐惧", "组合:极度恐惧（七项齐全）"
C_DD = {(y, lv): f"组合:回撤{lv}{y}年最大" for y in DD_YEARS for lv, _ in DD_LEVELS}
C_DD_FEAR = {y: f"组合:回撤接近{y}年最大+极度恐惧" for y in DD_YEARS}
C_BOTTOM = ("组合:极低估+初步止跌", "组合:极低估+周线止跌")
C_TOP = ("组合:极高估+过热跌破MA20", "组合:极高估+S2")
C_DATE_POOLED = {C_FEAR, C_FEAR_FULL, *C_DD_FEAR.values()}     # fear & greed is market-wide: one result per date
C_NAMES = [C_FEAR, C_FEAR_FULL] + list(C_DD.values()) + list(C_DD_FEAR.values()) + list(C_BOTTOM) + list(C_TOP)
C_EXPECT = {C_FEAR: "120 / 250 日好于任意一天", C_FEAR_FULL: "同上（2020 年起，样本少）",
            **{n: ("无优势" if y == 1 else "多半样本不足") for (y, _), n in C_DD.items()},
            **{n: ("无优势" if y == 1 else "多半样本不足") for y, n in C_DD_FEAR.items()},
            C_BOTTOM[0]: "最有希望的一组", C_BOTTOM[1]: "最有希望的一组", C_TOP[0]: "好于只看极高估", C_TOP[1]: "好于只看极高估",
            "overlay": "叠加可能缩短水下时间，收益差别小"}
OVERLAYS = ("v3_bottom", "v3_top", "v3_both")
OVERLAY_NAMES = {"v3_bottom": "v3 + 底部叠加", "v3_top": "v3 + 顶部叠加", "v3_both": "v3 + 两者"}
_FEAR = {}                                    # the run's fear & greed events: {"all": [dates], "full": [dates], "info": {…}}


def fear_events(rows, full):
    """rows [date, score, n] (data/history/fear_greed_daily.json). full=False: every day with ≥ 2 components (components
    added over time); full=True: only days with all of them. An event = the first day below FEAR_LEVEL after a day at or
    above it, at least FEAR_REARM trading days after the previous event. v1.5.1: from FEAR_FROM on (§0.7 "2010+"); the first
    day of the series is not an entry (the day before is unknown)."""
    k = max((r[2] for r in rows), default=0)
    ser = [r for r in rows if r[0] >= FEAR_FROM and (r[2] == k if full else r[2] >= 2)]
    out, last = [], -10 ** 9
    for j, (d, sc, _) in enumerate(ser):
        if j > 0 and sc < FEAR_LEVEL and ser[j - 1][1] >= FEAR_LEVEL and j - last >= FEAR_REARM:
            out.append(d)
            last = j
    return out, (ser[0][0] if ser else None)


def load_fear():
    doc = fm.read_json(os.path.join(fm.DATA_DIR, "history", "fear_greed_daily.json"), {}) or {}
    rows = [r for r in doc.get("rows") or [] if isinstance(r, list) and len(r) == 3 and fm.ymd(r[0]) and isinstance(r[1], (int, float))]
    _FEAR.clear()
    if len(rows) < 250:
        _FEAR["info"] = {"note": "no fear & greed daily history yet (fetch_market v15.5 writes it on weekends)"}
        log("Composite: " + _FEAR["info"]["note"])
        return
    a, a0 = fear_events(rows, False)
    f, f0 = fear_events(rows, True)
    _FEAR.update({"all": a, "full": f, "info": {"from": a0, "full_from": f0, "to": rows[-1][0], "events": len(a), "events_full": len(f)}})
    log(f"Composite: fear & greed {a0}…{rows[-1][0]}: {len(a)} 极度恐惧 entries (all 7 components from {f0}: {len(f)})")


def positions(dates, ds):
    """trading-day positions of the dates ds on an index's calendar (the first index day on or after each date)."""
    out = []
    for d in ds:
        j = bisect.bisect_left(dates, d)
        if j < len(dates) and (fm.d_of(dates[j]) - fm.d_of(d)).days <= 7:
            out.append(j)
    return sorted(set(out))


def drawdown_days(dates, closes, years, ratio):
    """The current decline = from the last closing high (all-time high so far) on. The first day of each decline on which
    its drawdown reaches `ratio` × the largest drawdown of the `years` before that high (window inside the history; at
    least DD_MIN_PRIOR). Only past prices are used."""
    out, peak, fired, prior = [], 0, False, None
    for i in range(1, len(closes)):
        if closes[i] >= closes[peak]:
            peak, fired, prior = i, False, None
            continue
        if fired:
            continue
        if prior is None:
            w0 = fm.years_before(fm.d_of(dates[peak]), years).isoformat()
            if w0 < dates[0]:
                prior = 0.0
            else:
                j0, hi, mdd = bisect.bisect_left(dates, w0), 0.0, 0.0
                for j in range(j0, peak + 1):
                    hi = max(hi, closes[j])
                    mdd = min(mdd, closes[j] / hi - 1)
                prior = mdd if mdd <= -DD_MIN_PRIOR else 0.0
        if prior < 0 and closes[i] / closes[peak] - 1 <= ratio * prior:
            out.append(i)
            fired = True
    return out


def pair_days(a_days, f_days, gap=PAIR_DAYS):
    """For each day a: the first day on which a fear event and a lie within `gap` trading days of each other (the later of
    the two: nothing from the future is used)."""
    out = []
    for a in a_days:
        cand = [max(a, f) for f in f_days if abs(f - a) <= gap]
        if cand:
            out.append(min(cand))
    return sorted(set(out))


def condition_days(item, A, wk_events, closes):
    """{name: (direction, [day indices])} of the composite conditions on one index (price closes; signals as published)."""
    dates, n = item["dates"], len(closes)
    out = {}
    a_share = item["market"] == "a"
    if item["code"] == FEAR_INDEX and _FEAR.get("all") is not None:
        out[C_FEAR] = (1, positions(dates, _FEAR["all"]))
        out[C_FEAR_FULL] = (1, positions(dates, _FEAR["full"]))
    near = {}
    for y in DD_YEARS:
        for lv, ratio in DD_LEVELS:
            days = drawdown_days(dates, closes, y, ratio)
            out[C_DD[(y, lv)]] = (1, days)
            if lv == "接近":
                near[y] = days
    if a_share and _FEAR.get("all") is not None:
        fpos = positions(dates, _FEAR["all"])
        for y in DD_YEARS:
            out[C_DD_FEAR[y]] = (1, pair_days(near[y], fpos))
    W = fs.V3_LOWHIGH_DAYS
    new_low = [i >= W - 1 and closes[i] < min(closes[i - W + 1:i]) for i in range(n)]
    m20, s20, zone = A["ma"][20], A["sst"][20], A["zone"]
    def edge(cond):
        return [i for i in range(1, n) if cond[i] and not cond[i - 1]]
    calm_up = [m20[i] is not None and closes[i] > m20[i] and not any(new_low[max(0, i - fs.V3_CALM_DAYS + 1):i + 1]) for i in range(n)]
    wk_up = [any(e in ("周线绿柱缩短过半", "周线翻红") for e in wk_events.get(i, [])) for i in range(n)]
    out[C_BOTTOM[0]] = (1, edge([zone[i] == 0 and calm_up[i] for i in range(n)]))
    out[C_BOTTOM[1]] = (1, edge([zone[i] == 0 and wk_up[i] for i in range(n)]))
    first_below = [i > 0 and m20[i] is not None and m20[i - 1] is not None and closes[i] < m20[i] and closes[i - 1] >= m20[i - 1]
                   and s20[i] != 1 and bool(A["over"][i]) for i in range(n)]
    out[C_TOP[0]] = (-1, edge([zone[i] == 4 and first_below[i] for i in range(n)]))
    out[C_TOP[1]] = (-1, edge([zone[i] == 4 and "S2" in A["swing"][i] for i in range(n)]))
    return out


def under_water(cl, e, look=C_HORIZONS[-1]):
    """Trading days from entry until the close is back at or above the entry close, after first falling below it;
    0 if it does not fall below within `look` days; None if it has not recovered by the end of the data."""
    below = next((k for k in range(1, min(look, len(cl) - 1 - e) + 1) if cl[e + k] < cl[e]), None)
    if below is None:
        return 0
    back = next((k for k in range(below + 1, len(cl) - e) if cl[e + k] >= cl[e]), None)
    return back


def active(days, n, span=PAIR_DAYS):
    """True on a condition day and the span − 1 trading days after it."""
    on = [False] * n
    for d in days:
        for k in range(d, min(n, d + span)):
            on[k] = True
    return on


def plan_v3_overlay(T_raw, zone, over, trend, events, closes, ma, sst, swing, sig, bottom=None, top=None):
    """Plan v3 exactly as fs.plan_v3 (a copy; a test checks they agree when no overlay is given), plus the pre-registered
    overlays (§0.7): bottom[i] → tier 2 of adding is allowed without the calm condition (no new 60-day low in 10 days);
    top[i] → when reducing is due (gap ≥ 10), reduce to the target at once."""
    ACT_MIN, V3_CALM_DAYS, V3_TIER_CAP, TRAIL_SIGMA, round5 = fs.ACT_MIN, fs.V3_CALM_DAYS, fs.V3_TIER_CAP, fs.TRAIL_SIGMA, fs.round5
    n = len(closes)
    held, action = [None] * n, [0] * n
    W = fs.V3_LOWHIGH_DAYS
    new_low = [i >= W - 1 and closes[i] < min(closes[i - W + 1:i]) for i in range(n)]
    new_high = [i >= W - 1 and closes[i] > max(closes[i - W + 1:i]) for i in range(n)]
    H, used_b, used_s, valve = None, set(), set(), False
    for i in range(n):
        T = T_raw[i]
        if T is None or ma[20][i] is None or ma[51][i] is None:
            H, used_b, used_s, valve = None, set(), set(), False
            continue
        if H is None:
            H = round5(T)
            held[i] = H
            continue
        if new_low[i]:
            used_b = set()
        if new_high[i]:
            used_s = set()
        gap = T - H
        if abs(gap) < ACT_MIN:
            used_b, used_s, valve = set(), set(), False
            held[i] = H
            continue
        c, m20, m51, s20, s51 = closes[i], ma[20][i], ma[51][i], sst[20][i], sst[51][i]
        if gap > 0:
            calm = not any(new_low[max(0, i - V3_CALM_DAYS + 1):i + 1])
            cand = []
            if calm and c > m20:
                cand.append(1)
            if (calm or (bottom is not None and bottom[i])) and c > m20 and (s20 == 1 or "回踩" in events[i]):
                cand.append(2)
            if calm and c > m20 and ("金叉" in events[i] or (i > 0 and trend[i] in ("转折", "上升") and trend[i - 1] == "下降")):
                cand.append(3)
            cand = [x for x in cand if x not in used_b]
            if cand:
                tier = max(cand)
                step = min(V3_TIER_CAP[tier], round5(T) - H)
                if step > 0:
                    used_b |= set(range(1, tier + 1))
                    action[i], H = step, H + step
        else:
            if top is not None and top[i]:
                step = round5(T) - H
                if step < 0:
                    used_s |= {1, 2, 3}
                    action[i], H = step, H + step
                held[i] = H
                continue
            trail = 1 - (TRAIL_SIGMA * sig[i] / 100 if sig[i] else 0.08)
            w0 = max(0, i - W + 1)
            lo_j = min(range(w0, i + 1), key=lambda j: (closes[j], -j))
            hi = max(closes[lo_j:i + 1])
            cand = []
            if c < m20 and s20 == 0:
                cand.append(1)
            if "死叉" in events[i] or (c < m20 and s20 == -1):
                cand.append(2)
            if c <= hi * trail or (c < m51 and s51 in (0, -1)) or ("S2" in swing[i] and m20 < m51):
                cand.append(3)
            cand = [x for x in cand if x not in used_s]
            if cand:
                tier = max(cand)
                step = max(-V3_TIER_CAP[tier], round5(T) - H)
                if step < 0:
                    used_s |= set(range(1, tier + 1))
                    action[i], H = step, H + step
            elif zone[i] == 4 and over[i] and not valve:
                step = max(-10, round5(T) - H)
                if step < 0:
                    valve = True
                    action[i], H = step, H + step
        held[i] = H
    return {"held": held, "action": action}


def max_under_water(dates, value, start):
    """The longest stretch (calendar days) the equity curve spent below its previous peak."""
    peak, since, worst = None, None, 0
    for j in range(start, len(dates)):
        v = value[j]
        if v is None:
            continue
        if peak is None or v >= peak:
            if since is not None:
                worst = max(worst, (fm.d_of(dates[j]) - fm.d_of(since)).days)
            peak, since = v, None
        elif since is None:
            since = dates[j - 1]
    if since is not None:
        worst = max(worst, (fm.d_of(dates[-1]) - fm.d_of(since)).days)
    return worst


def composite_part(item, A, wk_events, px, exec_ok, start, start_c, hk):
    """The three test layers of §0.7 on one index: ① event studies (20 / 60 / 120 / 250 days, worst interim loss, days to
    break even) ② v3's own moves split by the condition ③ v3 with the overlays."""
    dates, closes, n = item["dates"], item["closes"], len(item["closes"])
    cdays = condition_days(item, A, wk_events, closes)
    long_names = {C_FEAR, C_FEAR_FULL, *C_DD.values(), *C_DD_FEAR.values()}
    base = {s0: {d: {h: baseline(px, exec_ok, s0, d, h) for h in C_HORIZONS} for d in (1, -1)} for s0 in {start, start_c}}
    parts = {"main": {"events": {}, "base": base[start]}, "long": {"events": {}, "base": base[start_c]}}
    for name, (d, days) in cdays.items():
        key = "long" if name in long_names else "main"
        s0 = start_c if key == "long" else start
        days = [i for i in days if i >= s0 and px[i] is not None]
        rows = {h: study(px, dates, exec_ok, days, d, h) for h in C_HORIZONS}
        for r in rows[C_HORIZONS[-1]]:
            r["uw"] = under_water(px, r["e"]) if d > 0 else None
        uw = {r["i"]: r["uw"] for r in rows[C_HORIZONS[-1]]}
        for h in C_HORIZONS[:-1]:                       # break-even days for events too young for 250 days: from the shorter rows
            for r in rows[h]:
                r["uw"] = uw.get(r["i"], under_water(px, r["e"]) if d > 0 else None)
        parts[key]["events"][name] = {"dir": d, "rows": rows, "days": len(days),
                                      "stats": {h: summarize([x for x in rows[h] if x["indep"]], d, parts[key]["base"][d][h]) for h in C_HORIZONS}}
    # ② v3's moves split by the condition (a condition day within the last PAIR_DAYS trading days, that day included)
    split = {}
    v3_add = [i for i in range(start, n) if A["action"][i] > 0]
    v3_cut = [i for i in range(start, n) if A["action"][i] < 0]
    for name, (d, days) in cdays.items():
        on = active(days, n)
        moves = v3_add if d > 0 else v3_cut
        for label, sel in (("有", [i for i in moves if on[i]]), ("无", [i for i in moves if not on[i]])):
            nm = f"v3{'加仓' if d > 0 else '减仓'}|{name}|{label}"
            rows = {h: study(px, dates, exec_ok, sel, d, h) for h in (60, 120, 250)}
            split[nm] = {"dir": d, "rows": rows, "stats": {h: summarize([x for x in rows[h] if x["indep"]], d, base[start][d][h]) for h in (60, 120, 250)}}
    parts["split"] = {"events": split, "base": base[start]}
    # ③ overlays
    over = {}
    if any(h is not None for h in A["held"]):
        bot = active(sorted(set(cdays[C_BOTTOM[0]][1]) | set(cdays[C_BOTTOM[1]][1])), n)
        top = active(sorted(set(cdays[C_TOP[0]][1]) | set(cdays[C_TOP[1]][1])), n)
        args = (A["v2"]["target_raw"], A["zone"], A["over"], A["trend"], A["events"], closes, A["ma"], A["sst"], A["swing"], A["sig"])
        plans = {"v3": {"held": A["held"]}, "v3_bottom": plan_v3_overlay(*args, bottom=bot), "v3_top": plan_v3_overlay(*args, top=top),
                 "v3_both": plan_v3_overlay(*args, bottom=bot, top=top)}
        for key, P in plans.items():
            sim = simulate(dates, px, changes_only([None if h is None else h / 100 for h in P["held"]], start), exec_ok, start, hk=hk)
            m = metrics(dates, sim, start)
            if m:
                m["under_water_days"] = max_under_water(dates, sim["value"], start)
                m["days_changed"] = sum(1 for a, b in zip(P["held"], A["held"]) if a != b)
            over[key] = m
    return parts, over


def pool_by_date(per, name, h, part="cz_long"):
    """Market-wide conditions: the events of all indices on the same entry date count once (their results averaged),
    and dates closer than h trading days to the previous counted date are not independent."""
    by_date = {}
    for code, R in per.items():
        x = (R.get(part) or {}).get("events", {}).get(name)
        if not x:
            continue
        b = R[part]["base"][x["dir"]][h]
        for e in x["rows"][h]:
            by_date.setdefault(e["date"], []).append((x["dir"], e, b))
    rows, last_e = [], None
    for d in sorted(by_date):
        xs = by_date[d]
        if last_e is not None and len(fs_days_between(last_e, d)) < h:
            continue
        last_e = d
        dirn = xs[0][0]
        uws = [x[1].get("uw") for x in xs]
        e = {"date": d, "r": sum(x[1]["r"] for x in xs) / len(xs), "adv": min(x[1]["adv"] for x in xs) if dirn > 0 else max(x[1]["adv"] for x in xs),
             "uw": None if any(u is None for u in uws) else max(uws)}
        b = {"win": sum(x[2]["win"] for x in xs) / len(xs), "median": sum(x[2]["median"] for x in xs) / len(xs)}
        rows.append((f"{len(xs)}", dirn, e, b))
    if not rows:
        return {"n": 0}, 0.0, []
    return pooled_stats(rows), 1.0 if len(rows) >= 3 else 0.0, rows


_A_CAL = []                                    # the A-share trading calendar of the run (for date pooling)
_TIME_SKIPPED = []                             # v1.5.2: pooled indices not computed for lack of time in this run


def fs_days_between(a, b):
    i, j = bisect.bisect_left(_A_CAL, a), bisect.bisect_left(_A_CAL, b)
    return _A_CAL[i:j]


# ====================================================================== one index

def evaluate(item, a_dates, light=False):
    """light=True (an index only a fund needs, v1.5): the daily states only, for the fund backtests."""
    dates, closes = item["dates"], item["closes"]
    n = len(dates)
    A = fs.analyze(dates, closes, item["amounts"], item["val_obs"], item["basis"])
    hk = item["market"] == "hk"
    aset = set(a_dates or [])
    exec_ok = [(d in aset) if (hk and aset) else True for d in dates]
    if light:
        return {"A": A, "light": True, "exec_ok": exec_ok}
    wk_events, wk_ok = weekly_macd(dates, closes)
    # v3 with the weekly MACD filter: tier 3 of adding only when the weekly bar has improved (Round 41)
    P3w = fs.plan_v3(A["v2"]["target_raw"], A["zone"], A["over"], A["trend"], A["events"], closes, A["ma"], A["sst"], A["swing"], A["sig"],
                     tier3_ok=wk_ok)
    starts = [i for i in range(n) if A["held"][i] is not None]
    start = starts[0] if starts else next(i for i in range(n) if A["trend"][i] is not None)
    # v1.5: returns from the total-return index where there is one (from the first day both exist), signals from the price index
    tr = item.get("tr")
    if tr:
        start = max(start, next(i for i, x in enumerate(tr) if x is not None))
    px = tr or closes
    P4 = plan_v4(A["v2"]["target_raw"], A["zone"], A["over"], A["regime"], A["swing"])

    def decisions(s0):
        dec = {"always": changes_only([1.0] * n, s0),
               "cross": changes_only(cross_decisions(A, n, False), s0), "cross_trend": changes_only(cross_decisions(A, n, True), s0)}
        if starts:
            for key, held in (("v1", A["v1"]["held"]), ("v2", A["v2"]["held"]), ("v3", A["held"]), ("v3_weekly", P3w["held"]), ("v4", P4["held"])):
                dec[key] = changes_only([None if h is None else h / 100 for h in held], s0)
        return dec

    dec = decisions(start)
    sig = signal_days(A, wk_events, n)
    for name, days in article_days(closes, A["kf"]).items():
        if days:
            sig[name] = (1, days)

    def returns_part(cl, with_curves):
        """Everything measured in returns, on the closes `cl` (total-return or price)."""
        comp, comp_c, curves = {}, {}, {}
        for key, ds in dec.items():
            sim = simulate(dates, cl, ds, exec_ok, start, hk=hk)
            comp[key] = metrics(dates, sim, start)
            if with_curves:
                curves[key] = sim["value"]
            comp_c[key] = metrics(dates, simulate(dates, cl, ds, exec_ok, start, hk=hk, share="C"), start)
        base = {d: {h: baseline(cl, exec_ok, start, d, h) for h in HORIZONS} for d in (1, -1)}
        events = {}
        for name, (d, days) in sig.items():
            days = [i for i in days if i >= start]
            rows = {h: study(cl, dates, exec_ok, days, d, h) for h in HORIZONS}
            events[name] = {"dir": d, "rows": rows,
                            "stats": {h: summarize([x for x in rows[h] if x["indep"]], d, base[d][h]) for h in HORIZONS}}
        return {"comp": comp, "comp_c": comp_c, "curves": curves, "base": base, "events": events}

    main = returns_part(px, True)
    price = returns_part(closes, False) if tr else main
    # price-only, whole history: from the first day the trend (MA250 and its slope) exists (stays on the price index)
    start_long = next((i for i in range(n) if A["trend"][i] is not None), start)
    comp_long, events_long = {}, {}
    for key in LONG_STRATEGIES:
        ds_ = {"always": changes_only([1.0] * n, start_long), "cross": changes_only(cross_decisions(A, n, False), start_long),
               "cross_trend": changes_only(cross_decisions(A, n, True), start_long)}[key]
        comp_long[key] = metrics(dates, simulate(dates, closes, ds_, exec_ok, start_long, hk=hk), start_long)
    base_long = {d: {h: baseline(closes, exec_ok, start_long, d, h) for h in HORIZONS} for d in (1, -1)}
    for name, (d, days) in sig.items():
        if name in LONG_EVENTS:
            days = [i for i in days if i >= start_long]
            rows = {h: study(closes, dates, exec_ok, days, d, h) for h in HORIZONS}
            events_long[name] = {"dir": d, "rows": rows,
                                 "stats": {h: summarize([x for x in rows[h] if x["indep"]], d, base_long[d][h]) for h in HORIZONS}}
    # v1.5: composite conditions (§0.7); the drawdown and fear conditions need no valuation: whole history (where px exists)
    start_c = max(start_long, next(i for i, x in enumerate(px) if x is not None))
    cz, overlay = composite_part(item, A, wk_events, px, exec_ok, start, start_c, hk)
    # paper tracking: from TRACK_START on only, each rule starting from its own position on that day
    ts = bisect.bisect_left(dates, TRACK_START)
    paper = {"days": max(0, n - ts)}
    if ts < n and starts:
        for key, held in (("always", [100] * n), ("v3", A["held"]), ("v4", P4["held"])):
            ds_ = changes_only([None if h is None else h / 100 for h in held], ts)
            sim = simulate(dates, px, ds_, exec_ok, ts, hk=hk)
            v = [x for x in sim["value"][ts:] if x is not None]
            pk, mdd = v[0], 0.0
            for x in v:
                pk = max(pk, x)
                mdd = min(mdd, x / pk - 1)
            paper[key] = {"total": round((v[-1] - 1) * 100, 2), "mdd": round(mdd * 100, 2), "trades": sim["trades"],
                          "position_now": held[-1] if key != "always" else 100}
    return {"A": A, "start": start, "comp": main["comp"], "comp_c": main["comp_c"], "curves": main["curves"], "comp_long": comp_long,
            "paper": paper, "P4": P4, "basis": "tr" if tr else "price", "px": px,
            "price": {"comp": price["comp"], "comp_c": price["comp_c"], "events": price["events"], "base": price["base"]},
            "long": {"events": events_long, "base": base_long, "from": dates[start_long]}, "base": main["base"], "events": main["events"],
            "cz": cz["main"], "cz_long": cz["long"], "cz_split": cz["split"], "overlay": overlay, "cz_from": dates[start_c],
            "crashes": crashes(dates, closes, A, exec_ok), "fib": fib_days(dates, closes), "exec_ok": exec_ok}


# ====================================================================== data (the signal monitor's universe)

def parse_yeb(text):
    """pingzhongdata of 余额宝 000198 → (dates, annual rates as fractions) from Data_sevenDaysYearIncome."""
    m = re.search(r"Data_sevenDaysYearIncome\s*=\s*(\[.*?\]);", text, re.S)
    pts = json.loads(m.group(1)) if m else []
    out = {}
    for x in pts:
        if isinstance(x, list) and len(x) >= 2 and isinstance(x[1], (int, float)) and 0 < x[1] < 20:
            out[datetime.fromtimestamp(int(x[0]) / 1000, fm.BJ).date().isoformat()] = round(x[1] / 100, 6)
    ds = sorted(out)
    return ds, [out[d] for d in ds]


def cash_rate_from(ds, vs):
    """date → annual rate: the latest 七日年化 published on or before that date; CASH_BEFORE before the history starts."""
    def rate(d):
        j = bisect.bisect_right(ds, d) - 1
        return CASH_BEFORE if j < 0 else vs[j]
    return rate


def load_cash():
    """余额宝 history from the source; on failure the copy kept in data/history/yuebao.json (Actions cache); else v1.4's 1 %."""
    path = os.path.join(fm.DATA_DIR, "history", "yuebao.json")
    note = ""
    try:
        text = fm.get_bytes(YEB_URL, {"Referer": "https://fund.eastmoney.com/"}, attempts=2, timeout=40, deadline=60).decode("utf-8", "replace")
        ds, vs = parse_yeb(text)
        if len(ds) < 1000 or ds[0] > YEB_FIRST_LATEST:
            raise RuntimeError(f"only {len(ds)} points from {ds[0] if ds else '--'}")
        fm.write_if_changed(path, {"source": "余额宝 000198 七日年化", "dates": ds, "rates": vs}, ignore=())
        src = "余额宝"
    except Exception as e:
        note = f"余额宝 not available ({type(e).__name__}: {str(e)[:80]})"
        old = fm.read_json(path, {}) or {}
        ds, vs = old.get("dates") or [], old.get("rates") or []
        if len(ds) < 1000 or len(ds) != len(vs):
            log(f"Cash: {note}; no saved copy → fixed {CASH_YIELD * 100:.1f} %")
            return CASH_YIELD, {"source": "fixed", "rate": CASH_YIELD, "note": note}
        src = "余额宝（上次保存的）"
    rate = cash_rate_from(ds, vs)
    info = {"source": src, "before": CASH_BEFORE, "from": ds[0], "to": ds[-1], "last": vs[-1],
            "mean": round(sum(vs) / len(vs), 5), "points": len(ds)}
    if note:
        info["note"] = note
    log(f"Cash: {src} 七日年化 {ds[0]}…{ds[-1]} ({len(ds)} points, last {vs[-1] * 100:.3f} %); before {ds[0]} fixed {CASH_BEFORE * 100:.1f} %"
        + (f" [{note}]" if note else ""))
    return rate, info


def px_cached(key, today, full, recent=None):
    """rows {date: [values…]} of one history. full() → (rows, meta); recent(since) → rows from `since` (a Sunday) on."""
    path = os.path.join(fm.DATA_DIR, "history", "evidence_px", f"{key}.json")
    old = fm.read_json(path, {}) or {}
    rows, meta, full_at = dict(old.get("rows") or {}), dict(old.get("meta") or {}), old.get("full_at")
    try:
        mode = "full"
        if recent and rows and full_at and (today - fm.d_of(full_at)).days < PX_FULL_EVERY:
            since = fm.d_of(max(rows)) - timedelta(days=PX_RECENT_DAYS)
            since -= timedelta(days=(since.weekday() + 1) % 7)                    # a Sunday: CSI's phantom first row is dropped
            new = recent(since)
            common = [d for d in new if d in rows and rows[d] and rows[d][0]]
            if len(common) >= 5 and all(abs(new[d][0] / rows[d][0] - 1) <= PX_TOL for d in common):
                rows.update(new)
                mode = "recent"
            else:
                log(f"  {key}: the recent download disagrees with the saved history ({len(common)} common days) → full download")
        if mode == "full":
            rows, meta = full()
            full_at = today.isoformat()
        fm.write_if_changed(path, {"key": key, "full_at": full_at, "meta": meta, "rows": dict(sorted(rows.items()))}, ignore=())
        _PX_STATS[mode] += 1
        return rows, meta
    except Exception as e:
        last = max(rows) if rows else None
        if last and (today - fm.d_of(last)).days <= PX_MAX_AGE:
            log(f"  {key}: {type(e).__name__}: {str(e)[:90]}; using the saved history up to {last}")
            _PX_STATS["saved"] += 1
            return rows, meta
        raise


def csi_rows(code, start, today):
    """CSI index-perf from `start` (YYYYMMDD): {date: [close, amount, pe]}, name. No Eastmoney fill (weekly evidence)."""
    j = fm.get_json(fm.CSI_URL.format(code=code, start=start, end=today.strftime("%Y%m%d")), fm.CSI_HEADERS, attempts=3, timeout=60)
    data = j.get("data") if isinstance(j, dict) else None
    if not isinstance(data, list) or not data:
        raise RuntimeError("CSI returned no rows")
    out, name = {}, ""
    for r in data:
        if not isinstance(r, dict):
            continue
        d, c = fm.ymd(r.get("tradeDate")), fm.num(r.get("close"))
        if not d or d[5:] == "01-01" or fm.d_of(d).weekday() >= 5 or c is None or c <= 0:
            continue
        name = r.get("indexNameCn") or name
        a = fm.num(r.get("tradingValue"))
        out[d] = [c, a if a and a > 0 else None, fm.num(r.get("peg"))]
    return out, name


def csi_long(code, today):
    """(name, dates, closes, amounts, val_obs) of a CSI index, through the history cache."""
    def full():
        rows, nm = csi_rows(code, fs.CSI_START, today)
        return rows, {"name": nm}
    rows, meta = px_cached(f"csi_{code}", today, full, lambda since: csi_rows(code, since.strftime("%Y%m%d"), today)[0])
    if len(rows) < 250:
        raise RuntimeError(f"CSI: only {len(rows)} days")
    ds = sorted(rows)
    return (meta.get("name") or "", ds, [rows[d][0] for d in ds], [rows[d][1] for d in ds],
            [(d, rows[d][2], None) for d in ds if rows[d][2] is not None])


def em_long(secid, today):
    """Eastmoney daily K-line (one request for the whole history) with the saved copy as the fallback."""
    def full():
        ds, cl, am = fs.fetch_em(secid)
        return {d: [c, a] for d, c, a in zip(ds, cl, am)}, {}
    rows, _ = px_cached(f"em_{secid.replace('.', '_')}", today, full)
    ds = sorted(rows)
    return ds, [rows[d][0] for d in ds], [rows[d][1] for d in ds]


def dj_long(code, today):
    """蛋卷 weekly PE / PB with the saved copy as the fallback."""
    def full():
        return {d: [pe, pb] for d, pe, pb in fs.fetch_danjuan(code)}, {}
    rows, _ = px_cached(f"dj_{code}", today, full)
    return [(d, rows[d][0], rows[d][1]) for d in sorted(rows)]


def fetch_tr(code, today, start=None):
    """CSI index-perf closes of a total-return index → {date: close} (no Eastmoney fill, no PE)."""
    url = fm.CSI_URL.format(code=code, start=start or fs.CSI_START, end=today.strftime("%Y%m%d"))
    j = fm.get_json(url, fm.CSI_HEADERS, attempts=3, timeout=60)
    rows = j.get("data") if isinstance(j, dict) else None
    out = {}
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict):
            continue
        d, c = fm.ymd(r.get("tradeDate")), fm.num(r.get("close"))
        if d and d[5:] != "01-01" and fm.d_of(d).weekday() < 5 and c and c > 0:
            out[d] = c
    if len(out) < (250 if start is None else 1):
        raise RuntimeError(f"CSI returned {len(out)} rows")
    return out


def align_tr(dates, closes, tr):
    """The total-return closes on the price index's dates. A price day the TR index does not have (Eastmoney fill at the
    end, a missing row) moves with the price index (no dividend that day). Returns (aligned list or None, info)."""
    n = len(dates)
    k0 = next((i for i, d in enumerate(dates) if d in tr), None)
    if k0 is None:
        return None, {"note": "no common day"}
    out, filled, jumps = [None] * n, 0, 0
    out[k0] = tr[dates[k0]]
    for i in range(k0 + 1, n):
        if dates[i] in tr:
            out[i] = tr[dates[i]]
            if dates[i - 1] in tr and abs(math.log(out[i] / out[i - 1]) - math.log(closes[i] / closes[i - 1])) > 0.02:
                jumps += 1
        else:
            out[i] = out[i - 1] * closes[i] / closes[i - 1]
            filled += 1
    cover = 1 - filled / max(1, n - k0)
    info = {"from": dates[k0], "filled": filled, "cover": round(cover, 4), "jumps": jumps}
    if cover < TR_MIN_COVER or jumps > TR_MAX_JUMPS:
        info["note"] = f"not used: covers {cover * 100:.1f} % of the days, {jumps} days > 2 % apart from the price index"
        return None, info
    yrs = (fm.d_of(dates[-1]) - fm.d_of(dates[k0])).days / 365.25
    if yrs > 1:
        info["dividend_per_year"] = round(((out[-1] / out[k0]) / (closes[-1] / closes[k0])) ** (1 / yrs) * 100 - 100, 2)
    return out, info


def attach_tr(items, today):
    for it in items:
        tc = TR_CODES.get(it["code"])
        if not tc:
            continue
        try:
            trr, _ = px_cached(f"tr_{tc}", today, lambda: ({d: [c] for d, c in fetch_tr(tc, today).items()}, {}),
                               lambda since: {d: [c] for d, c in fetch_tr(tc, today, since.strftime("%Y%m%d")).items()})
            al, info = align_tr(it["dates"], it["closes"], {d: v[0] for d, v in trr.items()})
        except Exception as e:
            al, info = None, {"note": f"{type(e).__name__}: {e}"[:120]}
        info["code"] = tc
        it["tr_info"] = info
        if al:
            it["tr"] = al
        log(f"  {it['code']} total return {tc}: " + (f"from {info['from']}, {info['filled']} days filled from the price index, "
            f"dividends ≈ {info.get('dividend_per_year')} %/yr" if al else info.get("note", "not used")))
        fm.pause()


def load_universe(today):
    items, errors = [], {}
    extra = [c for c in fm.read_index_codes(fm.INDICES_FILE) if c not in {b[0] for b in fs.BROAD}][:fs.MAX_EXTRA]
    for code, name, psrc, vsrc in fs.BROAD + [(c, "", "csi", "csi") for c in extra]:
        try:
            if psrc == "csi":
                nm, ds, cl, am, vo = csi_long(code, today)
                basis, name = "pe_only", name or nm or code
            else:
                ds, cl, am = em_long(psrc.split(":", 1)[1], today)
                vo, basis = dj_long(vsrc.split(":", 1)[1], today), "avg"
            items.append({"code": code, "name": name, "group": "宽基" if any(code == b[0] for b in fs.BROAD) else "自选",
                          "market": "a", "dates": ds, "closes": cl, "amounts": am, "val_obs": vo, "basis": basis})
            items[-1]["egroup"] = "宽基" if items[-1]["group"] == "宽基" else "自选"
        except Exception as e:
            errors[code] = f"{type(e).__name__}: {e}"[:160]
        fm.pause()
    for code, name, secids, dj, basis in fs.HK:
        try:
            last = None
            for sid in secids:
                try:
                    ds, cl, am = em_long(sid, today)
                    break
                except Exception as e:
                    last = e
            else:
                raise RuntimeError(f"no K-line ({last})")
            items.append({"code": code, "name": name, "group": "港股", "market": "hk", "dates": ds, "closes": cl, "amounts": am,
                          "val_obs": dj_long(dj, today), "basis": basis, "egroup": "港股"})
        except Exception as e:
            errors[code] = f"{type(e).__name__}: {e}"[:160]
        fm.pause()
    sw, _ = fs.load_sw()
    for code, name, ds, cl, am, vo in sw:
        b = fs.SW_BASIS.get(code, "avg")
        items.append({"code": code, "name": name, "group": "行业", "market": "a", "dates": ds, "closes": cl, "amounts": am,
                      "val_obs": vo, "basis": b, "egroup": {"pb": "周期与金融", "pe": "稳定与成长"}.get(b, "其他行业")})
    # v1.5: indices that only the user's funds need (funds_map.json add_indices, as fetch_signals v1.6 monitors them). They were
    # missing here, so funds on them had no backtest. They are NOT pooled into the grades or the summaries (that keeps the
    # evidence comparable with earlier weeks, and many of them overlap a broad index): fund backtests and their own comparison only
    fmap = fm.read_json(os.path.join(fm.DATA_DIR, "funds_map.json"), {}) or {}
    have = {it["code"] for it in items} | set(errors)
    for c in (fmap.get("add_indices") or [])[:MAX_FUND_INDICES]:
        d = c if isinstance(c, dict) else {"code": c, "source": "csi"}
        code = str(d.get("code") or "")
        if code in have or code.startswith("801"):
            continue
        if time_left() < TIME_BUDGET * (1 - FUND_ONLY_LOAD_SHARE):          # v1.5.2: the pooled indices need the time more
            errors[code] = "not loaded (time: fund-only indices come last)"
            log(f"  {code}: not loaded (more than {FUND_ONLY_LOAD_SHARE:.0%} of the time budget used by loading)")
            continue
        have.add(code)
        try:
            if d.get("source") == "em":
                qid = str(d.get("qid") or "")
                if not (re.fullmatch(r"[0-9A-Z]{3,10}", code) and re.fullmatch(r"\d{1,3}\.[0-9A-Za-z]{1,12}", qid)):
                    continue
                ds, cl, am = em_long(qid, today)
                vo, basis, name = [], "pe_only", str(d.get("name") or code)[:20]
            elif re.fullmatch(r"[0-9A-Z]{6}", code):
                nm, ds, cl, am, vo = csi_long(code, today)
                basis, name = "pe_only", str(d.get("name") or nm or code)[:20]
            else:
                continue
            items.append({"code": code, "name": name, "group": "自选", "market": "a", "dates": ds, "closes": cl, "amounts": am,
                          "val_obs": vo, "basis": basis, "egroup": "自选", "fund_only": True})
        except Exception as e:
            errors[code] = f"{type(e).__name__}: {e}"[:160]
        fm.pause()
    for it in items:                                    # a hole in a history: the last continuous stretch only (as v1.1)
        k, _ = fs.last_segment(it["dates"])
        if k:
            it["dates"], it["closes"], it["amounts"] = it["dates"][k:], it["closes"][k:], it["amounts"][k:]
            it["val_obs"] = [o for o in it["val_obs"] if o[0] >= it["dates"][0]]
    attach_tr(items, today)
    return items, errors


_PER = {}                                     # the last build's per-index results (fund backtests reuse them)


def r1(x, nd=1):
    return None if x is None else round(x, nd)


def build(items, today_text):
    a_dates = next((it["dates"] for it in items if it["code"] == "000300"), None) or next((it["dates"] for it in items if it["market"] == "a"), [])
    per, details, crash_rows, fib_pool, errors = {}, {}, [], {r: [] for r in FIB_RATIOS + FIB_CONTROL}, {}
    fund_per = {}                                  # v1.5: indices only funds need (not pooled)
    _PER.clear()
    _TIME_SKIPPED.clear()
    for it in sorted(items, key=lambda x: bool(x.get("fund_only"))):       # the pooled universe first, then the fund-only indices
        if time_left() < 60:
            errors[it["code"]] = "time budget used up"
            if not it.get("fund_only"):
                _TIME_SKIPPED.append(it["code"])
            log(f"  {it['code']}: skipped (time budget used up)")
            continue
        try:
            R = evaluate(it, a_dates, light=bool(it.get("fund_only")) and not it.get("tr"))
        except Exception as e:
            errors[it["code"]] = f"{type(e).__name__}: {e}"[:160]
            log(f"  {it['code']}: failed ({errors[it['code']]})")
            continue
        _PER[it["code"]] = R
        if it.get("fund_only"):
            fund_per[it["code"]] = R
            if not R.get("light"):
                comp = R["comp"]
                v3 = comp.get("v3") or {}
                log(f"  {it['code']} {it['name']} (fund only, total return): {(comp.get('always') or {}).get('from')}…{(comp.get('always') or {}).get('to')}; "
                    + ", ".join(f"{k} {comp[k]['cagr']:+.1f}%/{comp[k]['mdd']:.0f}%" for k in ("always", "v3") if comp.get(k))
                    + (f"; v3 average position {v3.get('avg_weight')}%, {v3.get('trades_per_year')} trades/yr" if v3 else ""))
            continue
        per[it["code"]] = R
        for c in R["crashes"]:
            crash_rows.append({"code": it["code"], "name": it["name"], **c})
        base = R["price"]["base"][1][60]               # Fibonacci levels are a price pattern: price closes, price baseline
        for r, days in R["fib"].items():
            for x in study(it["closes"], it["dates"], R["exec_ok"], [i for i in days if i >= R["start"]], 1, 60):
                if x["indep"]:
                    fib_pool[r].append((x["r"], base))
        comp = R["comp"]
        log(f"  {it['code']} {it['name']}{' (total return)' if R['basis'] == 'tr' else ''}: {comp['always']['from']}…{comp['always']['to']}; "
            + ", ".join(f"{k} {comp[k]['cagr']:+.1f}%/{comp[k]['mdd']:.0f}%" for k in STRATEGIES if comp.get(k)))
        # weekly curves for the app (step 3)
        dates = it["dates"]
        wk = [j for j in range(R["start"], len(dates)) if j == len(dates) - 1 or fm.d_of(dates[j]).isocalendar()[1] != fm.d_of(dates[j + 1]).isocalendar()[1]]
        details[it["code"]] = {"code": it["code"], "name": it["name"], "dates": [int(dates[j].replace("-", "")) for j in wk],
                               "close": [round(it["closes"][j], 2) for j in wk],
                               "curves": {k: [round(R["curves"][k][j], 4) for j in wk] for k in R["curves"]},
                               "held_v3": [R["A"]["held"][j] for j in wk]}
    # pooled grades per signal
    names = sorted({nm for R in per.values() for nm in R["events"]})
    signals = []
    for nm in names:
        pooled, share = pool(per, nm, 60)
        g, checks = grade(pooled, share) if pooled.get("n") else ("样本不足", ["没有事件"])
        by_index = {c: {h: {k: R["events"][nm]["stats"][h].get(k) for k in ("n", "win", "median", "base_win", "base_median")} for h in HORIZONS}
                    for c, R in per.items() if nm in R["events"]}
        groups = {}
        for gname in GROUPS:                             # per group; a group-only 已验证 needs the pooled result to agree
            codes = {it["code"] for it in items if it.get("egroup") == gname and it["code"] in per}
            if not codes:
                continue
            gp, gs = pool(per, nm, 60, codes)
            if not gp.get("n"):
                continue
            gg, gc = group_grade(g, *grade(gp, gs))
            groups[gname] = {"grade": gg, "checks": gc, "pooled": gp, "share_ok": round(gs, 2), "indices": len(codes)}
        signals.append({"name": nm, "dir": pooled.get("dir"), "grade": g, "checks": checks, "pooled": pooled, "share_ok": round(share, 2),
                        "groups": groups, "by_index": by_index})
    composite = composite_report(per, a_dates)
    # v1.5: the same grades with every index on its price index (= the basis up to v1.4), for comparison
    signals_price = []
    for nm in names:
        pooled, share = pool(per, nm, 60, part="price")
        g, checks = grade(pooled, share) if pooled.get("n") else ("样本不足", ["没有事件"])
        signals_price.append({"name": nm, "dir": pooled.get("dir"), "grade": g, "checks": checks, "pooled": pooled, "share_ok": round(share, 2)})
    # rule comparison summary across indices
    def comp_summary(key, codes, src=None):
        out = {}
        for k in STRATEGIES:
            if k == "always":
                continue
            P = {c: (per[c][src] if src else per[c]) for c in codes}
            rows = [(P[c][key][k], P[c][key]["always"]) for c in codes if P[c][key].get(k) and P[c][key].get("always")]
            if rows:
                out[k] = {"indices": len(rows), "mdd_better": sum(1 for a, b in rows if a["mdd"] > b["mdd"]),
                          "cagr_better": sum(1 for a, b in rows if a["cagr"] > b["cagr"]),
                          "median_cagr_gap": round(statistics.median(a["cagr"] - b["cagr"] for a, b in rows), 2),
                          "median_mdd_gap": round(statistics.median(a["mdd"] - b["mdd"] for a, b in rows), 2),
                          "median_trades_per_year": statistics.median(a["trades_per_year"] for a, b in rows if a["trades_per_year"] is not None)}
        return out
    egroup = {it["code"]: it.get("egroup") for it in items}
    summary = {"A": comp_summary("comp", list(per)), "C": comp_summary("comp_c", list(per)),
               "groups": {g: comp_summary("comp", [c for c in per if egroup.get(c) == g]) for g in GROUPS},
               "A_price": comp_summary("comp", list(per), "price"), "C_price": comp_summary("comp_c", list(per), "price")}
    # price-only, whole history
    long_signals = []
    for nm in LONG_EVENTS:
        pooled, share = pool(per, nm, 60, part="long")
        if not pooled.get("n"):
            continue
        g, checks = grade(pooled, share)
        long_signals.append({"name": nm, "dir": pooled.get("dir"), "grade": g, "checks": checks, "pooled": pooled, "share_ok": round(share, 2),
                             "by_index": {c: {60: {k: R["long"]["events"][nm]["stats"][60].get(k) for k in ("n", "win", "median", "base_win", "base_median")}}
                                          for c, R in per.items() if nm in R["long"]["events"]}})
    long_summary = {}
    for k in LONG_STRATEGIES[1:]:
        rows = [(R["comp_long"][k], R["comp_long"]["always"]) for R in per.values() if R["comp_long"].get(k) and R["comp_long"].get("always")]
        if rows:
            long_summary[k] = {"indices": len(rows), "mdd_better": sum(1 for a, b in rows if a["mdd"] > b["mdd"]),
                               "cagr_better": sum(1 for a, b in rows if a["cagr"] > b["cagr"]),
                               "median_cagr_gap": round(statistics.median(a["cagr"] - b["cagr"] for a, b in rows), 2),
                               "median_mdd_gap": round(statistics.median(a["mdd"] - b["mdd"] for a, b in rows), 2)}
    pp = [R["paper"] for R in per.values() if R["paper"].get("v3")]
    paper_summary = {"indices": len(pp), "days": max((x["days"] for x in pp), default=0)}
    for k in PAPER:
        xs = [x[k]["total"] for x in pp if x.get(k)]
        if xs:
            paper_summary[k] = {"median_total": round(statistics.median(xs), 2), "trades": sum(x[k]["trades"] for x in pp if x.get(k))}
    if pp:
        paper_summary["v4_better"] = sum(1 for x in pp if x["v4"]["total"] > x["v3"]["total"])
        paper_summary["v4_worse"] = sum(1 for x in pp if x["v4"]["total"] < x["v3"]["total"])
    fib = {}
    for r, xs in fib_pool.items():
        if xs:
            fib[str(r)] = {"n": len(xs), "win": round(100 * sum(1 for x, _ in xs if x > 0) / len(xs), 1),
                           "median": round(100 * statistics.median(x for x, _ in xs), 2),
                           "base_win": round(sum(b["win"] for _, b in xs) / len(xs), 1), "control": r in FIB_CONTROL}
    months = [c["months_to_bottom"] for c in crash_rows]
    crash_sum = {"n": len(crash_rows), "median_months": r1(statistics.median(months)) if months else None,
                 "p25": r1(sorted(months)[len(months) // 4]) if months else None, "p75": r1(sorted(months)[3 * len(months) // 4]) if months else None}
    for label in ("m3", "m5_5", "m8"):
        xs = [c[label] for c in crash_rows if c[label] is not None]
        crash_sum[label + "_vs_bottom_median"] = r1(statistics.median(xs)) if xs else None
    xs = [c["v3_first_add"]["vs_bottom"] for c in crash_rows if c["v3_first_add"]]
    crash_sum["v3_vs_bottom_median"] = r1(statistics.median(xs)) if xs else None
    item_of = {it["code"]: it for it in items}

    def index_row(c, R):
        it = item_of[c]
        row = {"code": c, "name": it["name"], "group": it["group"], "egroup": egroup.get(c), "basis": R["basis"],
               "comparison": R["comp"], "comparison_c": R["comp_c"], "comparison_long": R["comp_long"],
               "long_from": R["long"]["from"], "paper": R["paper"], "base60": {"buy": R["base"][1][60], "sell": R["base"][-1][60]}}
        if it.get("tr_info"):
            row["tr"] = it["tr_info"]
        if R["basis"] == "tr":
            row["comparison_price"], row["comparison_c_price"] = R["price"]["comp"], R["price"]["comp_c"]
        return row
    indices = [index_row(c, R) for c, R in per.items()]
    fund_indices = [{"code": c, "name": item_of[c]["name"], **({"basis": R["basis"], "comparison": R["comp"], "comparison_price": R["price"]["comp"],
                                                               "tr": item_of[c].get("tr_info")} if not R.get("light") else {"basis": "states only"})}
                    for c, R in fund_per.items()]
    doc = {"schema": 1, "version": EVIDENCE_VERSION, "generated_beijing": today_text, "rules": fs.RULES,
           "costs": {"A": {"buy": BUY_FEE, "redeem": REDEEM}, "C": {"buy": 0, "redeem": C_REDEEM, "service_fee": C_SERVICE_FEE},
                     "cash_yield": CASH_RATE if not callable(CASH_RATE) else None, "cash": CASH_INFO,
                     "hk_settle_days": HK_SETTLE_DAYS, "round_trip_for_grades": ROUND_TRIP}, "groups": GROUPS,
           "strategies": STRATEGY_NAMES, "summary": summary, "signals": signals, "signals_price": signals_price, "indices": indices,
           "fund_indices": fund_indices, "tr_codes": TR_CODES, "composite": composite,
           "extra": {"crashes": crash_rows, "crash_summary": crash_sum, "fib": fib},
           "long": {"strategies": LONG_STRATEGIES, "summary": long_summary, "signals": long_signals},
           "paper": {"start": TRACK_START, "rules": PAPER, "summary": paper_summary}, "errors": errors}
    return doc, details


def cz_extra(rows, d):
    """worst interim result and days to break even over the counted events."""
    if not rows:
        return {}
    adv = [e["adv"] for e in rows]
    out = {"worst_interim_median": round(100 * statistics.median(adv), 2), "worst_interim": round(100 * (min(adv) if d > 0 else max(adv)), 2)}
    if d > 0:
        uw = [e.get("uw") for e in rows]
        known = [x for x in uw if x is not None]
        out.update({"break_even_median_days": statistics.median(known) if known else None, "never_below": sum(1 for x in known if x == 0),
                    "not_recovered": sum(1 for x in uw if x is None)})
    return out


def composite_report(per, a_dates):
    _A_CAL[:] = list(a_dates or [])
    long_names = {C_FEAR, C_FEAR_FULL, *C_DD.values(), *C_DD_FEAR.values()}
    conds = []
    for nm in C_NAMES:
        part = "cz_long" if nm in long_names else "cz"
        d = next((R[part]["events"][nm]["dir"] for R in per.values() if nm in (R.get(part) or {}).get("events", {})), None)
        if d is None:
            conds.append({"name": nm, "grade": "样本不足", "checks": ["没有数据（例如还没有恐惧贪婪的每日历史）"], "pooled": {}, "expect": C_EXPECT.get(nm)})
            continue
        pooled, extra, grades = {}, {}, {}
        for h in C_HORIZONS:
            _, share = pool(per, nm, h, part=part)
            if nm in C_DATE_POOLED:
                st, _, rows = pool_by_date(per, nm, h, part)
                rows = [e for _, _, e, _ in rows]
            else:
                st, _ = pool(per, nm, h, part=part)
                rows = [e for R in per.values() for e in ((R.get(part) or {}).get("events", {}).get(nm, {}).get("rows", {}).get(h, [])) if e["indep"]]
            pooled[h] = st
            extra[h] = cz_extra(rows, d)
            if h in (60, 250):
                grades[h] = grade(st, share) if st.get("n") else ("样本不足", ["没有事件"])
        conds.append({"name": nm, "dir": d, "period": "whole history" if part == "cz_long" else "from the first day with valuation",
                      "date_pooled": nm in C_DATE_POOLED, "grade": grades[60][0], "checks": grades[60][1],
                      "grade_250": grades[250][0], "checks_250": grades[250][1], "pooled": pooled, "extra": extra, "expect": C_EXPECT.get(nm)})
    split = []
    names = sorted({k for R in per.values() for k in (R.get("cz_split") or {}).get("events", {})})
    for nm in names:
        pooled = {h: pool(per, nm, h, part="cz_split")[0] for h in (60, 120, 250)}
        split.append({"name": nm, "pooled": pooled})
    over_sum = {}
    for key in OVERLAYS:
        rows = [(R["overlay"][key], R["overlay"]["v3"]) for R in per.values() if (R.get("overlay") or {}).get(key) and R["overlay"].get("v3")]
        if rows:
            over_sum[key] = {"indices": len(rows), "cagr_better": sum(1 for a, b in rows if a["cagr"] > b["cagr"]),
                             "mdd_better": sum(1 for a, b in rows if a["mdd"] > b["mdd"]),
                             "under_water_shorter": sum(1 for a, b in rows if a["under_water_days"] < b["under_water_days"]),
                             "changed": sum(1 for a, _ in rows if a["days_changed"]),
                             "median_cagr_gap": round(statistics.median(a["cagr"] - b["cagr"] for a, b in rows), 2),
                             "median_mdd_gap": round(statistics.median(a["mdd"] - b["mdd"] for a, b in rows), 2),
                             "median_under_water_gap": statistics.median(a["under_water_days"] - b["under_water_days"] for a, b in rows)}
    return {"pre_registered": "2026-11-20", "horizons": list(C_HORIZONS), "fear": _FEAR.get("info", {}), "conditions": conds,
            "v3_split": split, "overlay": {"names": OVERLAY_NAMES, "summary": over_sum,
                                           "by_index": {c: R["overlay"] for c, R in per.items() if R.get("overlay")}},
            "expect": C_EXPECT, "params": {"fear_level": FEAR_LEVEL, "fear_rearm": FEAR_REARM, "dd_years": list(DD_YEARS),
                                           "dd_levels": [list(x) for x in DD_LEVELS], "dd_min_prior": DD_MIN_PRIOR, "pair_days": PAIR_DAYS,
                                           "fear_index": FEAR_INDEX}}


def fund_backtests(items, per):
    """第三期: each fund in data/funds_map.json with an index and ≥ 3 years of NAV: the index's v3 position applied to the
    fund's accumulated NAV (decided on the index's close of that day or before, executed at the fund's next NAV), with the
    fund's own costs (C shares by name, ETFs on exchange), against holding the fund."""
    fmap = fm.read_json(os.path.join(fm.DATA_DIR, "funds_map.json"), {}) or {}
    idx_dates = {it["code"]: it["dates"] for it in items}
    out = {}
    for code, row in (fmap.get("funds") or {}).items():
        ic = row.get("index") if isinstance(row, dict) else None
        if not ic or ic not in per or ic not in idx_dates:
            continue
        nav = fm.read_json(os.path.join(fm.DATA_DIR, "history", "fund_nav", f"{code}.json"), {}) or {}
        ds, vs = nav.get("dates") or [], nav.get("nav") or []
        adj = nav.get("adj")
        nav_basis = "accumulated"
        if isinstance(adj, list) and len(adj) == len(ds) and all(isinstance(x, (int, float)) and x > 0 for x in adj):
            vs, nav_basis = adj, "reinvested"         # v1.5: dividends reinvested (fetch_funds v1.9), like the total-return indices
        if len(ds) < 750 or len(ds) != len(vs):
            continue
        held, idd = per[ic]["A"]["held"], idx_dates[ic]
        w = []
        for d in ds:
            j = bisect.bisect_right(idd, d) - 1
            w.append(None if j < 0 or held[j] is None else held[j] / 100)
        start = next((k for k, x in enumerate(w) if x is not None), None)
        if start is None or len(ds) - start < 500:
            continue
        share = "E" if row.get("kind") == "etf" else ("C" if str(row.get("name") or "").rstrip().endswith("C") else "A")
        ok = [True] * len(ds)
        out[code] = {"index": ic, "method": row.get("method"), "share": share, "nav_basis": nav_basis, "kind": row.get("kind"),
                     "v3": metrics(ds, simulate(ds, vs, changes_only(w, start), ok, start, share=share), start),
                     "always": metrics(ds, simulate(ds, vs, changes_only([1.0] * len(ds), start), ok, start, share=share), start)}
    return out


# ====================================================================== 第三期 v1.5: the fund's own trend (§0.2d-4)
OWN_KINDS = ("active", "enhanced")             # funds whose NAV can drift away from their index
OWN_SIGNALS = ["S3", "状态:熊市", "趋势转为下降"] + [C_DD[(y, lv)] for y in DD_YEARS for lv, _ in DD_LEVELS]
OWN_HORIZONS = (60, 120, 250)


def trend_signal_days(A, dates, closes):
    """The trend-type signals of §0.2d-4 on one series: S3, entry into 熊市, the trend turning 下降, the drawdown conditions."""
    n = len(dates)
    out = {"S3": [i for i in range(n) if "S3" in A["swing"][i]],
           "状态:熊市": [i for i in range(1, n) if A["regime"][i] == "熊市" and A["regime"][i - 1] != "熊市"],
           "趋势转为下降": [i for i in range(1, n) if A["trend"][i] == "下降" and A["trend"][i - 1] is not None and A["trend"][i - 1] != "下降"]}
    for y in DD_YEARS:
        for lv, ratio in DD_LEVELS:
            out[C_DD[(y, lv)]] = drawdown_days(dates, closes, y, ratio)
    return out


def own_state(A, dates, closes):
    """The fund's own technical state on its last NAV day (RSI / MACD / weekly MACD for reference only)."""
    i = len(dates) - 1
    peak = max(range(i + 1), key=lambda j: (closes[j], j))
    wk, _ = weekly_macd(dates, closes)
    last_wk = max(wk) if wk else None
    s3 = [j for j in range(i + 1) if "S3" in A["swing"][j]]
    ma250 = A["ma"][250][i]
    return {"date": dates[i], "nav": round(closes[i], 4), "trend": A["trend"][i], "regime": A["regime"][i],
            "ma250": None if ma250 is None else round(ma250, 4), "above_ma250": None if ma250 is None else closes[i] > ma250,
            "s3_last": dates[s3[-1]] if s3 else None, "drawdown": round((closes[i] / closes[peak] - 1) * 100, 1), "peak": dates[peak],
            "rsi14": None if A["rsi"][i] is None else round(A["rsi"][i], 1),
            "macd_hist": None if A["hist"][i] is None else round(A["hist"][i], 4),
            "weekly_macd": {"date": dates[last_wk], "event": wk[last_wk][0]} if last_wk is not None else None}


def fund_trend(items, per):
    """For every active / enhanced fund with ≥ 3 years of NAV: the trend-type signals computed on its own NAV (valuation
    still from its index) next to the same signals of its index, both measured on the fund's NAV; pooled over active funds."""
    fmap = fm.read_json(os.path.join(fm.DATA_DIR, "funds_map.json"), {}) or {}
    item_of = {it["code"]: it for it in items}
    rows_own, rows_idx, funds = {}, {}, {}
    for code, row in sorted((fmap.get("funds") or {}).items()):
        if not isinstance(row, dict) or row.get("kind") not in OWN_KINDS:
            continue
        ic = row.get("index")
        if ic not in per or ic not in item_of or time_left() < 60:
            continue
        nav = fm.read_json(os.path.join(fm.DATA_DIR, "history", "fund_nav", f"{code}.json"), {}) or {}
        ds, vs = nav.get("dates") or [], nav.get("adj") or nav.get("nav") or []
        if len(ds) < 750 or len(ds) != len(vs):
            continue
        it = item_of[ic]
        try:
            Af = fs.analyze(ds, vs, [None] * len(ds), [o for o in it["val_obs"] if o[0] >= ds[0]], it["basis"])
        except Exception as e:
            log(f"  fund {code}: own trend failed ({type(e).__name__}: {e})"[:160])
            continue
        Ai, idd = per[ic]["A"], it["dates"]
        own = trend_signal_days(Af, ds, vs)
        idx_raw = trend_signal_days(Ai, idd, it["closes"])
        idx = {k: positions(ds, [idd[i] for i in v]) for k, v in idx_raw.items()}      # the index's signal days on the fund's calendar
        start = next((i for i in range(len(ds)) if Af["trend"][i] is not None), None)
        if start is None:
            continue
        ok = [True] * len(ds)
        base = {d: {h: baseline(vs, ok, start, d, h) for h in OWN_HORIZONS} for d in (1, -1)}
        fund_stats = {}
        for name in OWN_SIGNALS:
            d = -1 if name in ("S3", "状态:熊市", "趋势转为下降") else 1
            for src, days, sink in (("own", own[name], rows_own), ("index", idx[name], rows_idx)):
                days = [i for i in days if i >= start]
                rows = {h: study(vs, ds, ok, days, d, h) for h in OWN_HORIZONS}
                sink.setdefault(name, []).append((code, d, rows, base[d]))
                fund_stats.setdefault(name, {})[src] = {h: summarize([x for x in rows[h] if x["indep"]], d, base[d][h]) for h in OWN_HORIZONS}
        st_i = len(idd) - 1
        funds[code] = {"index": ic, "kind": row.get("kind"), "nav_basis": "reinvested" if nav.get("adj") else "accumulated",
                       "own": own_state(Af, ds, vs), "index_state": {"date": idd[st_i], "trend": Ai["trend"][st_i], "regime": Ai["regime"][st_i]},
                       "signals": fund_stats}
    pooled = []
    active = {c for c, f in funds.items() if f["kind"] == "active"}
    for name in OWN_SIGNALS:
        entry = {"name": name}
        for src, sink in (("own", rows_own), ("index", rows_idx)):
            res = {}
            for h in OWN_HORIZONS:
                rows = [(c, d, e, b[h]) for c, d, rr, b in sink.get(name, []) if c in active for e in rr[h] if e["indep"]]
                st = pooled_stats(rows) if rows else {"n": 0}
                res[h] = st
            entry[src] = res
            entry[src + "_grade"] = grade(res[60], 1.0)[0] if res[60].get("n") else "样本不足"
        pooled.append(entry)
    log(f"Fund trend: {len(funds)} active / enhanced funds ({len(active)} active pooled)")
    return {"kinds": list(OWN_KINDS), "signals": OWN_SIGNALS, "horizons": list(OWN_HORIZONS), "pooled": pooled, "funds": funds,
            "note": "valuation from the fund's index; signals from the fund's own dividend-reinvested NAV vs from the index, both measured on the NAV"}


def main():
    global STARTED
    STARTED = time.monotonic()
    log(f"fetch_evidence.py {EVIDENCE_VERSION} (rules {fs.RULES})")
    now = datetime.now(fm.BJ)
    if os.environ.get("MARKET_TODAY"):
        now = datetime.fromisoformat(os.environ["MARKET_TODAY"]).replace(tzinfo=fm.BJ)
    fm.NOW = now
    global CASH_RATE, CASH_INFO
    CASH_RATE, CASH_INFO = load_cash()
    load_fear()
    for k in _PX_STATS:
        _PX_STATS[k] = 0
    items, load_err = load_universe(now.date())
    log(f"History cache: {_PX_STATS['recent']} histories updated with the last {PX_RECENT_DAYS} days, {_PX_STATS['full']} downloaded in full, "
        f"{_PX_STATS['saved']} from the saved copy (source failed)")
    log(f"Loaded {len(items)} indices ({len(load_err)} failed: {sorted(load_err)}) in {time.monotonic() - STARTED:.0f}s"
        + "".join(f"\n  {c}: {m}" for c, m in sorted(load_err.items())))
    if not items:
        log("Nothing loaded; previous files kept.")
        sys.exit(1)
    doc, details = build(items, now.strftime("%Y-%m-%d %H:%M:%S"))
    doc["funds"] = fund_backtests(items, _PER)
    doc["fund_trend"] = fund_trend(items, _PER)
    log(f"Fund backtests: {len(doc['funds'])} funds")
    doc["errors"].update(load_err)
    log(f"Computed in {time.monotonic() - STARTED:.0f}s")
    # v1.5.2: an incomplete week must not replace a complete one
    prev = fm.read_json(os.path.join(fm.DATA_DIR, "evidence.json"), {}) or {}
    prev_codes = {i.get("code") for i in prev.get("indices", []) if isinstance(i, dict)}
    missing = sorted(prev_codes - {i["code"] for i in doc["indices"]})
    if prev_codes and (_TIME_SKIPPED or len(missing) > MAX_MISSING):
        log(f"Incomplete run: {len(doc['indices'])} of last week's {len(prev_codes)} indices computed"
            + (f"; out of time before {', '.join(_TIME_SKIPPED[:12])}{' …' if len(_TIME_SKIPPED) > 12 else ''}" if _TIME_SKIPPED else "")
            + (f"; missing {', '.join(missing[:12])}{' …' if len(missing) > 12 else ''}" if missing else "")
            + f" — evidence.json of {prev.get('generated_beijing', '--')} kept, nothing written.")
        log_v15(doc)
        return
    if missing:
        log(f"Missing this week (sources failed; the other indices are published): {', '.join(missing)}")
    out_dir = os.path.join(fm.DATA_DIR, "evidence")
    written = sum(1 for c, d in details.items() if fm.write_if_changed(os.path.join(out_dir, f"{c}.json"), d, ignore=()))
    saved = fm.write_if_changed(os.path.join(fm.DATA_DIR, "evidence.json"), doc, ignore=("generated_beijing",))
    g = {}
    for s in doc["signals"]:
        g[s["grade"]] = g.get(s["grade"], 0) + 1
    log(f"Grades: {g}" + "".join(f"\n  {s_['grade']}: {s_['name']} ({s_['pooled'].get('win')}% vs {s_['pooled'].get('base_win')}% any day, "
                                    f"{s_['pooled'].get('n')} events)" for s_ in doc["signals"] if s_["grade"] in ("已验证", "有倾向")))
    for k, v in doc["summary"]["A"].items():
        log(f"  {STRATEGY_NAMES[k]}: smaller max drawdown than always-invested on {v['mdd_better']}/{v['indices']}, higher return on "
            f"{v['cagr_better']}/{v['indices']}; median gap {v['median_cagr_gap']:+.2f}%/yr, drawdown {v['median_mdd_gap']:+.1f} points; "
            f"{v['median_trades_per_year']} trades/yr")
    log_v15(doc)
    log(f"evidence.json {'saved' if saved else 'unchanged'}, {written} detail files written; took {time.monotonic() - STARTED:.0f}s")


def log_v15(doc):
    """v1.5.1: the v1.5 results in the log, so that the log alone can be checked."""
    pct = lambda x: "--" if x is None else f"{x:.1f}%"
    def st(q):
        q = q or {}
        return f"{pct(q.get('win'))} vs {pct(q.get('base_win'))} any day, {q.get('n', 0)} events" if q.get("n") else "no events"
    sp = (doc["summary"].get("A_price") or {}).get("v3")
    if sp:
        log(f"  on price indices only (the v1.4 basis): v3 higher return on {sp['cagr_better']}/{sp['indices']}, median gap "
            f"{sp['median_cagr_gap']:+.2f}%/yr, drawdown {sp['median_mdd_gap']:+.1f} points")
    cz = doc.get("composite") or {}
    if cz:
        f = cz.get("fear") or {}
        log(f"Composite conditions (pre-registered {cz.get('pre_registered')}; fear & greed {f.get('from')}…{f.get('to')}, "
            f"{f.get('events')} entries, all 7 components from {f.get('full_from')}: {f.get('events_full')}):")
        for c in cz.get("conditions", []):
            p = c.get("pooled") or {}
            x = (c.get("extra") or {}).get(250) or {}
            log(f"  {c['name']}: {c.get('grade')} (250 d: {c.get('grade_250', '--')}); 60 d {st(p.get(60))}; 250 d {st(p.get(250))}"
                + (f"; break-even median {x.get('break_even_median_days')} days, {x.get('not_recovered')} not recovered" if c.get("dir", 1) > 0 and x else "")
                + (" [one per date]" if c.get("date_pooled") else ""))
        sp_ = {x["name"]: x["pooled"] for x in cz.get("v3_split", [])}
        for c in cz.get("conditions", []):
            k = "加仓" if c.get("dir", 1) > 0 else "减仓"
            a, b = sp_.get(f"v3{k}|{c['name']}|有"), sp_.get(f"v3{k}|{c['name']}|无")
            if a and (a.get(120) or {}).get("n"):
                log(f"  v3 {k} with {c['name']} in the last 20 days: 120 d {st(a.get(120))}; without: {st((b or {}).get(120))}")
        for k, o in ((cz.get("overlay") or {}).get("summary") or {}).items():
            log(f"  {OVERLAY_NAMES.get(k, k)} vs v3: higher return {o['cagr_better']}/{o['indices']} (median {o['median_cagr_gap']:+.2f}%/yr), "
                f"smaller drawdown {o['mdd_better']}/{o['indices']} ({o['median_mdd_gap']:+.1f} points), shorter under water "
                f"{o['under_water_shorter']}/{o['indices']} ({o['median_under_water_gap']:+.0f} days), changed on {o['changed']}")
    ft = doc.get("fund_trend") or {}
    if ft.get("pooled"):
        log("Active funds, own NAV vs index (60 days, measured on the NAV):")
        for x in ft["pooled"]:
            log(f"  {x['name']}: own {x.get('own_grade')} ({st((x.get('own') or {}).get(60))}) | index {x.get('index_grade')} ({st((x.get('index') or {}).get(60))})")


if __name__ == "__main__":
    main()
