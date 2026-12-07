# -*- coding: utf-8 -*-
"""
生成【演示用】ETF 日频数据（v2.1 口径：15 只 + 生命周期盘口字段）。

字段口径按 v2.1 手册：
  low_pct      日内最大跌幅 (Low-PrevClose)/PrevClose %，用于一类预警替代收盘涨跌幅
  tail_share   尾盘 30 分钟成交额占全天比重 %，build.py 再算 tail_ratio = 占比 / MA20(占比)
  basis_chg    年化基差率日变动 bp（负=贴水走阔），无对应期指的标的置空
  skew_chg     25Δ 风险逆转日变动 bp（可选），创业板置空

校准锚点：2026-01 减持、Q2 约 1700 亿、9/1 起核心宽基 6759.6 亿、单日峰值 895.7 亿。
"""
import csv
import datetime as dt
import os
import random

random.seed(20261201)
BASE = os.path.dirname(os.path.abspath(__file__))
OUT_CSV = os.path.join(BASE, "data", "etf_daily.csv")

HOLIDAYS = {
    "2026-01-01", "2026-01-02",
    "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19", "2026-02-20",
    "2026-04-06", "2026-05-01", "2026-05-04", "2026-05-05",
    "2026-06-19", "2026-09-25",
    "2026-10-01", "2026-10-02", "2026-10-05", "2026-10-06", "2026-10-07",
}

ETFS = [
    ("510300", "华泰柏瑞沪深300ETF", 1, 1.00, 1.550, 888.30, 45.0, 0.20, 0.00),
    ("510310", "易方达沪深300ETF",   1, 1.00, 1.230, 240.00, 12.0, 0.14, 0.06),
    ("510330", "华夏沪深300ETF",     1, 1.00, 1.180, 165.00, 10.0, 0.10, 0.04),
    ("159919", "嘉实沪深300ETF",     1, 1.00, 4.150, 300.00,  8.0, 0.07, 0.03),
    ("510050", "华夏上证50ETF",      1, 0.90, 2.950, 566.60, 25.0, 0.12, 0.10),
    ("510500", "南方中证500ETF",     1, 1.10, 7.900, 168.00, 18.0, 0.07, 0.10),
    ("512100", "南方中证1000ETF",    1, 1.20, 2.550, 232.00, 15.0, 0.03, 0.10),
    ("159915", "易方达创业板ETF",    1, 1.25, 2.200, 300.00, 30.0, 0.12, 0.22),
    ("588000", "华夏科创50ETF",      1, 1.30, 1.050, 430.00, 28.0, 0.15, 0.35),
]

NEW_ETFS = [
    ("563360", "A500ETF华泰柏瑞", 1, 1.00, 1.30, 385.00, 25.0, 0.40, 0.45),
    ("159352", "A500ETF南方",     1, 1.00, 1.32, 358.00, 22.0, 0.25, 0.28),
    ("512050", "A500ETF华夏",     1, 1.00, 1.31, 323.00, 20.0, 0.18, 0.20),
    ("560170", "央企科技引领ETF",  2, 1.15, 1.05,  12.80,  4.0, 0.09, 0.04),
    ("562850", "央企现代能源ETF",  2, 0.85, 1.02,   8.50,  3.0, 0.05, 0.02),
    ("561580", "央企红利ETF",      2, 0.75, 1.00,   5.30,  3.0, 0.03, 0.01),
]

NO_FUTURE = {"159915", "588000"}      # 无对应期指，basis 置空
NO_OPTION = {"159915"}                # 无对应期权，skew 置空
SPLIT = {
    "510050": [("2026-10-21", 2.0)],     # 常规 1 拆 2
    "561580": [("2026-07-15", 1.37)],    # 非整数折算（白名单外，触发兜底告警）
}
EXIT_PREM_PROXY = -0.05                   # 与 build.py 的 EXIT_PREM 一致

JAN_CUT = {"510300": 198.00, "510050": 154.75, "512100": 47.77}

PHASES = [
    ("2026-01-05", "2026-01-30", -0.025),
    ("2026-02-02", "2026-02-27",  0.015),
    ("2026-03-02", "2026-03-31", -0.010),
    ("2026-04-01", "2026-04-30", -0.070),
    ("2026-05-06", "2026-05-29",  0.055),
    ("2026-06-01", "2026-06-30",  0.025),
    ("2026-07-01", "2026-07-31",  0.030),
    ("2026-08-03", "2026-08-31",  0.060),
    ("2026-09-01", "2026-09-30", -0.030),
    ("2026-10-08", "2026-10-30", -0.045),
    ("2026-11-02", "2026-11-26", -0.060),
]
BACKFILL = ("2025-07-01", "2025-12-31", 0.08)

DIST = {}
SPIKE_WINDOW = ("2026-09-01", "2026-11-26")
SPIKE_AMT = 895.7
SEP_TOTAL = 6759.6
SEP_NEW_TOTAL = 850.0
Q2_TOTAL = 1700.0
Q3_TOTAL = 150.0


def trading_days(a, b):
    d, out = a, []
    while d <= b:
        if d.weekday() < 5 and d.isoformat() not in HOLIDAYS:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def phase_days(a, b):
    return trading_days(dt.date.fromisoformat(a), dt.date.fromisoformat(b))


def index_path():
    all_days, rets = [], {}
    for a, b, target in [BACKFILL] + PHASES:
        days = phase_days(a, b)
        if not days:
            continue
        raw = [random.gauss(0, 0.0068) for _ in days]
        drift = (target - sum(raw)) / len(days)
        for d, r in zip(days, raw):
            rets[d] = r + drift
        all_days.extend(days)
    all_days.sort()
    lvl, out = 4200.0, []
    for d in all_days:
        lvl *= (1 + rets[d])
        out.append((d, lvl))
    px = {}
    prev = None
    for d, lv in out:
        px[d] = 0.0 if prev is None else (lv / prev - 1) * 100
        prev = lv
    win = [d for d, _ in out if SPIKE_WINDOW[0] <= d.isoformat() <= SPIKE_WINDOW[1]]
    worst = min(win, key=lambda d: px[d])
    if px[worst] > -1.5:
        need = (-1.5 - px[worst]) / 100.0
        rets[worst] += need
        peers = [d for d in win if d != worst]
        for d in peers:
            rets[d] -= need / len(peers)
        lvl, out = 4200.0, []
        for d in sorted(rets):
            lvl *= (1 + rets[d])
            out.append((d, lvl))
    return out


def allocate(total, n, rng=0.55, p_neg=0.30):
    for _ in range(200):
        mag = [random.lognormvariate(0, rng) * (-1.0 if random.random() < p_neg else 1.0)
               for _ in range(n)]
        gross = sum(abs(x) for x in mag)
        s = sum(mag)
        if gross > 0 and s > 0.22 * gross:
            return [total * x / s for x in mag]
    return [total / n] * n


def main():
    idx = index_path()
    idxmap = dict(idx)
    dates = [d for d, _ in idx]
    idx0 = idx[0][1]

    pxmap = {}
    prev = None
    for d, lv in idx:
        pxmap[d] = 0.0 if prev is None else (lv / prev - 1) * 100
        prev = lv
    win = [d for d in dates if SPIKE_WINDOW[0] <= d.isoformat() <= SPIKE_WINDOW[1]]
    spike_day = min(win, key=lambda d: pxmap[d])

    shares, flow_amt = {}, {}

    def run_pool(pool, sep_total):
        for code, name, tier, beta, nav0, s0, amt_base, w_sep, w_q2 in pool:
            cur = s0
            jan_days = phase_days("2026-01-05", "2026-01-30")
            cut = JAN_CUT.get(code, 0.0)
            cuts = allocate(cut, len(jan_days), 0.30, 0.0) if cut else [0.0] * len(jan_days)
            for d, c in zip(jan_days, cuts):
                cur -= c
                shares[(code, d)] = cur
                flow_amt[(code, d)] = -c * nav0

            for d in trading_days(dt.date(2026, 2, 2), dt.date(2026, 3, 31)):
                small = random.gauss(0, amt_base * 0.06)      # 平静期也有日常申赎噪音
                cur += small / (nav0 * (idxmap[d] / idx0) ** beta)
                shares[(code, d)] = cur
                flow_amt[(code, d)] = small

            for (a, b, total, w, pn) in (
                ("2026-04-01", "2026-06-30", Q2_TOTAL, w_q2, 0.36),
                ("2026-07-01", "2026-08-31", Q3_TOTAL, w_sep, 0.34),
            ):
                days = phase_days(a, b)
                amts = allocate(total * w, len(days), 0.55, pn)
                for d, amt in zip(days, amts):
                    nav = nav0 * (idxmap[d] / idx0) ** beta
                    cur += amt / nav
                    shares[(code, d)] = cur
                    flow_amt[(code, d)] = amt

            days = phase_days(*SPIKE_WINDOW)
            amts = allocate(sep_total * w_sep, len(days), 0.62, 0.28)
            k = days.index(spike_day) if spike_day in days else None
            if k is not None:
                rest_total = sep_total * w_sep - SPIKE_AMT * w_sep
                rest = [a for i, a in enumerate(amts) if i != k]
                s = sum(rest)
                if abs(s) > 1e-9:
                    rest = [x * rest_total / s for x in rest]
                it = iter(rest)
                amts = [SPIKE_AMT * w_sep if i == k else next(it) for i in range(len(days))]
            for d, amt in zip(days, amts):
                nav = nav0 * (idxmap[d] / idx0) ** beta
                cur += amt / nav
                shares[(code, d)] = cur
                flow_amt[(code, d)] = amt

    run_pool(ETFS, SEP_TOTAL)
    run_pool(NEW_ETFS, SEP_NEW_TOTAL)

    rows = []
    for d in dates:
        px = pxmap[d]
        for code, name, tier, beta, nav0, s0, amt_base, w_sep, w_q2 in ETFS + NEW_ETFS:
            if (code, d) not in shares:
                continue
            sh = shares[(code, d)]
            nav = nav0 * (idxmap[d] / idx0) ** beta
            for (sdate, sratio) in SPLIT.get(code, []):
                if d.isoformat() >= sdate:
                    sh *= sratio          # 份额折算：份额放大、净值缩小
                    nav /= sratio
            flow = flow_amt.get((code, d), 0.0)
            big = min(abs(flow) / 90.0, 2.4)

            if flow > 200:
                tail = random.uniform(22, 32)
                prem = random.uniform(0.18, 0.45)
                basis = -random.uniform(10, 20)
                skew = -random.uniform(12, 24)
            elif flow > 60:
                tail = random.uniform(12, 19)
                prem = random.uniform(0.00, 0.15)
                basis = -random.uniform(2, 9)
                skew = -random.uniform(-2, 8)
            elif flow > 0:
                tail = random.uniform(10, 15)
                prem = random.uniform(-0.06, 0.10)
                basis = -random.uniform(0, 5)
                skew = -random.uniform(-4, 5)
            else:
                tail = random.uniform(10, 17)
                prem = random.uniform(-0.20, 0.06)
                basis = random.uniform(-3, 6)
                skew = random.uniform(-4, 8)
            # 出货形态有惯性：一旦出现，次日延续的概率很高
            sig_on = False
            if px > 0.4 and flow < 0:
                p = 0.85 if DIST.get(code) else 0.45
                sig_on = random.random() < p
            DIST[code] = sig_on

            if sig_on:
                tail = random.uniform(18, 26)
                prem = -random.uniform(0.06, 0.28)

            # 尾盘 30 分钟涨跌幅：托底日尾盘往上拉，压单日尾盘往下砸
            if sig_on:
                tail_ret = -random.uniform(0.25, 0.95)
            elif flow > 200:
                tail_ret = random.uniform(0.15, 0.80)
            else:
                tail_ret = random.gauss(0, 0.22)

            # 日内最大跌幅：盘中会比收盘更难看，托底日尤甚
            if flow > 200 and px < 0:
                low = px - random.uniform(1.2, 2.6)
            elif flow > 60:
                low = px - random.uniform(0.4, 1.9)
            else:
                low = px - random.uniform(0.15, 1.1)
            low = max(-9.5, min(3.0, low))

            close = nav * (1 + prem / 100)
            amt = (amt_base
                   * (1 + 1.9 * big)
                   * (0.80 + 0.35 * random.random())
                   * (1 + 0.45 * min(abs(px) / 2.0, 2.0)))
            if sig_on:
                amt *= random.uniform(1.7, 2.3)

            rows.append([
                d.isoformat(), code, name,
                round(sh, 2), round(nav, 4), round(close, 4),
                round(amt, 2), round(px, 2), round(low, 2), round(prem, 3),
                round(tail, 1), round(tail_ret, 2),
                "" if code in NO_FUTURE else round(basis, 1),
                "" if code in NO_OPTION else round(skew, 1),
            ])

    os.makedirs(os.path.dirname(OUT_CSV), exist_ok=True)
    with open(OUT_CSV, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["date", "code", "name", "shares_yi", "nav", "close",
                    "amount_yi", "index_pct", "low_pct", "premium_pct",
                    "tail_share", "tail_ret", "basis_chg", "skew_chg"])
        w.writerows(rows)
    print("写出 %d 行 / %d 只 / 峰值日 %s" % (len(rows), len(ETFS + NEW_ETFS), spike_day))


if __name__ == "__main__":
    main()
