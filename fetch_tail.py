# -*- coding: utf-8 -*-
"""
用东方财富 5 分钟线补 tail_share / tail_ret（Tushare 分钟接口限 1 次/小时，不可用）。

tail_share = 14:30–15:00 成交量 / 全日成交量 × 100
tail_ret   = 收盘价 / 14:30 前最后一根收盘 − 1  （%，尾盘 30 分钟涨跌）

用法：
  python fetch_tail.py --probe     # 只打印一只标的的解析结果，核对字段
  python fetch_tail.py --write     # 回填 etf_daily.csv
"""
import argparse
import csv
import json
import os
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
sys.path.insert(0, HERE)
import store  # noqa: E402
ETF = os.path.join(DATA, "etf_daily.csv")
UA = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}
KLT, FQT = 5, 0          # 5 分钟、不复权


def secid(code):
    return f"{'1' if code[0] == '5' else '0'}.{code}"


def fetch_bars(code, start="20260101", end="20261231"):
    """东财单次返回有长度上限，按 end 向前翻页直到覆盖 start"""
    import datetime as dt
    out, cur, guard = [], end, 0
    while guard < 30:
        url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get?"
               f"secid={secid(code)}&fields1=f1,f2,f3,f4,f5"
               "&fields2=f51,f52,f53,f54,f55,f56,f57"
               f"&klt={KLT}&fqt={FQT}&end={cur}&lmt=10000")
        js = None
        for attempt in range(4):
            try:
                r = urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30)
                js = json.loads(r.read().decode("utf-8"))
                break
            except Exception as e:
                if attempt == 3:
                    raise
                time.sleep(3.0 * (2 ** attempt))
        data = (js or {}).get("data") or {}
        kl = data.get("klines") or []
        if not kl:
            break
        out = kl + out
        earliest = kl[0].split(",")[0][:10].replace("-", "")
        if earliest <= start:
            break
        nxt = (dt.date(int(earliest[:4]), int(earliest[4:6]), int(earliest[6:]))
               - dt.timedelta(days=1)).strftime("%Y%m%d")
        if nxt >= cur:
            break
        cur = nxt
        guard += 1
        time.sleep(0.15)
    return out, data.get("name", "")


def parse_days(klines):
    """按日期聚合。东财 f52=开盘 f53=收盘，成交量在 f56"""
    days = {}
    for line in klines:
        p = line.split(",")
        if len(p) < 7:
            continue
        ts = p[0]
        _open, close, vol = float(p[1]), float(p[2]), float(p[5])
        d, hm = ts.split(" ")
        days.setdefault(d, []).append((hm, close, vol))
    for d in days:
        days[d].sort()
    return days


def tail_of(bars):
    if len(bars) < 10:
        return None, None
    total = sum(b[2] for b in bars)
    tw = [b for b in bars if "14:30" <= b[0] <= "15:00"]
    if not tw or total <= 0:
        return None, None
    share = sum(b[2] for b in tw) / total * 100
    pre = [b for b in bars if b[0] < "14:30"]
    if not pre:
        return None, None
    base = pre[-1][1]
    ret = (bars[-1][1] / base - 1) * 100 if base else None
    return round(share, 4), (round(ret, 4) if ret is not None else None)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--write", action="store_true")
    a = ap.parse_args()

    with open(os.path.join(DATA, "etf_universe.csv"), encoding="utf-8-sig") as f:
        uni = [(r["code"].strip(), r["name"].strip()) for r in csv.DictReader(f) if r.get("code")]

    with open(ETF, encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
        cols = list(rows[0].keys())
    close_ref = {(r["date"], r["code"]): float(r["close"]) for r in rows}

    tail, close_chk = {}, []
    for i, (code, name) in enumerate(uni):
        try:
            kl, emname = fetch_bars(code)
        except Exception as e:
            print(f"[!] {code} {e}")
            continue
        days = parse_days(kl)
        for d, bars in days.items():
            sh, rt = tail_of(bars)
            if sh is not None:
                tail[(d, code)] = (sh, rt)
            ref = close_ref.get((d, code))
            if ref and bars:
                close_chk.append(abs(bars[-1][1] / ref - 1) * 100)
        print(f"  {code} {name[:12]:14s} {len(days)} 天  最新 {max(days) if days else '-'}", flush=True)
        time.sleep(1.2)

    if close_chk:
        close_chk.sort()
        n = len(close_chk)
        bad = sum(1 for x in close_chk if x > 0.3)
        print(f"[校验] 分钟线收盘 vs 日线收盘：中位偏差 {close_chk[n//2]:.3f}%，"
              f"偏差>0.3% 的 {bad}/{n}（{100*bad/n:.1f}%）")

    print(f"[*] tail 覆盖 {len(tail)} 个(日,标的)")
    if tail:
        vs = sorted(v[0] for v in tail.values())
        n = len(vs)
        print(f"    tail_share 中位 {vs[n//2]:.2f}%  p10 {vs[n//10]:.2f}%  p90 {vs[9*n//10]:.2f}%")
        rs = sorted(v[1] for v in tail.values() if v[1] is not None)
        m = len(rs)
        print(f"    tail_ret   中位 {rs[m//2]:+.3f}%  p10 {rs[m//10]:+.3f}%  p90 {rs[9*m//10]:+.3f}%")

    if a.probe:
        k = sorted(tail)[:3]
        for x in k:
            print("  样例", x, tail[x])
        return 0

    if a.write and tail:
        n = store.patch(ETF, {k: {"tail_share": v[0],
                                  **({"tail_ret": v[1]} if v[1] is not None else {})}
                              for k, v in tail.items()})
        m = store.manifest(ETF)
        print(f"[OK] 已回填 tail {n} 行；表内合计 {m['rows']} 行")
    return 0


if __name__ == "__main__":
    sys.exit(main())
