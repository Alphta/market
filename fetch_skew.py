# -*- coding: utf-8 -*-
"""
从 Tushare 期权链自算 25Δ 风险逆转（skew），回填 etf_daily.csv 的 skew_chg 列。

口径：
  skew_t   = 25Δ put IV − 25Δ call IV（同日、同到期）
  skew_chg = skew_t − skew_{t-1}，换月日置空（不同到期不可比）

近似：欧式、无分红（q=0）、r=2%。skew 关心两侧之差，绝对 IV 不可当真实值用。

用法：
  python fetch_skew.py --start 20260101 --end 20261130
  python fetch_skew.py --probe          # 只看有哪些标的的期权可用
"""
import argparse
import csv
import json
import math
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fetch_tushare as F  # noqa: E402
import store  # noqa: E402

DATA = os.path.join(HERE, "data")
ETF = os.path.join(DATA, "etf_daily.csv")
CACHE = os.path.join(DATA, "_optbasic.json")
R, Q = 0.02, 0.0
MIN_DAYS = 5


# ------------------------------------------------------------------ BS
def _nd(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price(S, K, T, sig, call):
    if T <= 0 or sig <= 0:
        return max(0.0, (S - K) if call else (K - S))
    d1 = (math.log(S / K) + (R - Q + 0.5 * sig * sig) * T) / (sig * math.sqrt(T))
    d2 = d1 - sig * math.sqrt(T)
    if call:
        return S * math.exp(-Q * T) * _nd(d1) - K * math.exp(-R * T) * _nd(d2)
    return K * math.exp(-R * T) * _nd(-d2) - S * math.exp(-Q * T) * _nd(-d1)


def bs_delta(S, K, T, sig, call):
    if T <= 0 or sig <= 0:
        return 0.0
    d1 = (math.log(S / K) + (R - Q + 0.5 * sig * sig) * T) / (sig * math.sqrt(T))
    return math.exp(-Q * T) * (_nd(d1) if call else _nd(d1) - 1.0)


def implied_vol(price, S, K, T, call):
    """二分法反解；价格越界返回 None"""
    if price <= 0 or T <= 0:
        return None
    intr = max(0.0, (S - K) if call else (K - S))
    if price < intr * 0.98:
        return None
    lo, hi = 1e-4, 3.0
    if bs_price(S, K, T, hi, call) < price:
        return None
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if bs_price(S, K, T, mid, call) < price:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def iv_at_delta(pts, target):
    """pts: [(|delta|, iv)]，按 |delta| 升序；线性插值"""
    pts = sorted([p for p in pts if p[1] is not None])
    if len(pts) < 2:
        return None
    for (d0, v0), (d1, v1) in zip(pts, pts[1:]):
        if d0 <= target <= d1 and d1 > d0:
            return v0 + (v1 - v0) * (target - d0) / (d1 - d0)
    return None


# ------------------------------------------------------------------ 合约表
def load_opt_basic(ts, codes):
    if os.path.exists(CACHE):
        with open(CACHE, encoding="utf-8") as f:
            raw = json.load(f)
    else:
        raw = {}
        for opt in codes:
            r = ts.call("opt_basic", opt_code=opt)
            for x in ts.rows(r):
                raw[x["ts_code"]] = {"opt": x["opt_code"], "mat": x["maturity_date"],
                                     "k": float(x["exercise_price"]),
                                     "cp": x["call_put"]}
            time.sleep(0.15)
        with open(CACHE, "w", encoding="utf-8") as f:
            json.dump(raw, f)
    return {k: v for k, v in raw.items() if v["opt"] in codes}


def opt_code_of(code):
    return f"OP{code}.{'SH' if code[0] == '5' else 'SZ'}"


# ------------------------------------------------------------------ 主流程
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="20260101")
    ap.add_argument("--end", default="20261130")
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--write", action="store_true", help="回填 etf_daily.csv")
    a = ap.parse_args()

    tok = open(os.path.join(DATA, "tushare_token.txt"), encoding="utf-8-sig").read().strip()
    ts = F.TS(tok)

    with open(os.path.join(DATA, "etf_universe.csv"), encoding="utf-8-sig") as f:
        uni = [r["code"].strip() for r in csv.DictReader(f) if r.get("code")]
    codes = {opt_code_of(c) for c in uni}
    basic = load_opt_basic(ts, codes)
    have = sorted({v["opt"] for v in basic.values()})
    print(f"[*] 有期权的标的：{have}（{len(basic)} 个合约）")
    if a.probe:
        return 0

    with open(ETF, encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    dates = sorted({r["date"] for r in rows})
    spot = {}
    for r in rows:
        spot.setdefault(r["date"], {})[r["code"]] = float(r["close"])

    # 逐日拉期权行情（按交易所，一次一天）
    quotes = {}
    for i, d in enumerate(dates):
        ymd = d.replace("-", "")
        if not (a.start <= ymd <= a.end):
            continue
        for ex in ("SSE", "SZSE"):
            try:
                r = ts.call("opt_daily", trade_date=ymd, exchange=ex)
            except RuntimeError as e:
                print(f"[!] {d} {ex} {e}")
                continue
            for x in ts.rows(r):
                m = basic.get(x["ts_code"])
                if not m:
                    continue
                px = float(x.get("close") or 0)
                if px <= 0:
                    continue
                quotes.setdefault((d, m["opt"]), []).append((m["mat"], m["k"], m["cp"], px))
        if i % 20 == 0:
            print(f"  {d} 累计 {len(quotes)} 组", flush=True)
        time.sleep(0.05)

    # 每(日,标的)算一次 25Δ 风险逆转
    skew = {}
    for (d, opt), qs in quotes.items():
        code = opt[2:].split(".")[0]
        S = spot.get(d, {}).get(code)
        if not S:
            continue
        mats = sorted({q[0] for q in qs})
        dd = d.replace("-", "")
        mats = [m for m in mats if (time.mktime(time.strptime(m, "%Y%m%d"))
                                    - time.mktime(time.strptime(dd, "%Y%m%d"))) / 86400 >= MIN_DAYS]
        if not mats:
            continue
        mat = mats[0]
        T = (time.mktime(time.strptime(mat, "%Y%m%d"))
             - time.mktime(time.strptime(dd, "%Y%m%d"))) / 86400 / 365.0
        calls, puts = [], []
        for (m, k, cp, px) in qs:
            if m != mat or k <= 0:
                continue
            if abs(k / S - 1) > 0.25:          # 只看近月平值±25%，远离的流动性差
                continue
            iv = implied_vol(px, S, k, T, cp == "C")
            if iv is None:
                continue
            dl = abs(bs_delta(S, k, T, iv, cp == "C"))
            (calls if cp == "C" else puts).append((dl, iv))
        if len(calls) < 2 or len(puts) < 2:
            continue
        pc, pp = iv_at_delta(calls, 0.25), iv_at_delta(puts, 0.25)
        if pc is None or pp is None:
            continue
        skew[(d, code)] = (mat, (pp - pc) * 100.0)   # 百分点

    # 日差，换月置空
    out = {}
    last = {}
    for (d, code) in sorted(skew):
        mat, v = skew[(d, code)]
        pv = last.get((code,))
        if pv and pv[0] == mat:
            out[(d, code)] = round(v - pv[1], 4)
        last[(code,)] = (mat, v)

    n_opt = len({c for _, c in out})
    print(f"[*] skew 覆盖 {len(out)} 个(日,标的)，{n_opt} 只，{len(set(d for d,_ in out))} 个交易日")
    if out:
        vs = sorted(v for v in out.values())
        n = len(vs)
        print(f"    分布 min {vs[0]:.2f} p25 {vs[n//4]:.2f} 中位 {vs[n//2]:.2f} "
              f"p75 {vs[3*n//4]:.2f} max {vs[-1]:.2f}，≤−8 占 "
              f"{100*sum(1 for x in vs if x <= -8)/n:.1f}%")

    if a.write and out:
        n = store.patch(ETF, {k: {"skew_chg": v} for k, v in out.items()})
        m = store.manifest(ETF)
        print(f"[OK] 已回填 skew_chg {n} 行；表内合计 {m['rows']} 行")
    return 0


if __name__ == "__main__":
    sys.exit(main())
