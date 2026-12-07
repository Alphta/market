# -*- coding: utf-8 -*-
"""
抓取沪深300自由流通市值（tushare index_dailybasic.float_mv），供力度面板归一化。

  float_mv 单位：元 → 本表存亿元（÷1e8）
  --start/--end：YYYYMMDD；默认从 20200101 到今天
  --check：只验证接口，不落盘

合并规则：按 date 只增不减；已存在日期不覆盖（除非新值非空且旧值为空）。
"""
import argparse
import csv
import datetime as dt
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from fetch_tushare import TS  # noqa: E402

OUT = os.path.join(HERE, "data", "market_float_mv.csv")
FIELDS = ["date", "hs300_float_mv_yi"]
INDEX = "000300.SH"


def token_of(explicit=None):
    if explicit:
        return explicit
    if os.environ.get("TUSHARE_TOKEN"):
        return os.environ["TUSHARE_TOKEN"]
    p = os.path.join(HERE, "data", "tushare_token.txt")
    with open(p, encoding="utf-8") as f:
        return f.read().strip()


def read_old():
    if not os.path.exists(OUT):
        return {}
    with open(OUT, encoding="utf-8-sig") as f:
        return {r["date"]: r for r in csv.DictReader(f)}


def merge(rows):
    old = read_old()
    for r in rows:
        cur = old.get(r["date"])
        if cur is None:
            old[r["date"]] = {f: r.get(f, "") for f in FIELDS}
        elif not str(cur.get("hs300_float_mv_yi", "")).strip():
            cur["hs300_float_mv_yi"] = r["hs300_float_mv_yi"]
    ordered = [old[d] for d in sorted(old)]
    tmp = OUT + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for r in ordered:
            w.writerow({k: r.get(k, "") for k in FIELDS})
    os.replace(tmp, OUT)
    return len(ordered)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="20200101")
    ap.add_argument("--end", default=dt.date.today().strftime("%Y%m%d"))
    ap.add_argument("--token")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()

    ts = TS(token_of(a.token))
    resp = ts.call("index_dailybasic", fields="trade_date,float_mv",
                   ts_code=INDEX, start_date=a.start, end_date=a.end)
    rows = []
    for it in TS.rows(resp):
        d = str(it.get("trade_date") or "")
        v = it.get("float_mv")
        if len(d) == 8:
            d = "%s-%s-%s" % (d[:4], d[4:6], d[6:])
        try:
            yi = round(float(v) / 1e8, 2)
        except (TypeError, ValueError):
            continue
        rows.append({"date": d, "hs300_float_mv_yi": yi})
    rows.sort(key=lambda r: r["date"])
    if a.check:
        print("[check] %s %d 行，最新 %s = %.2f 亿元"
              % (INDEX, len(rows), rows[-1]["date"], rows[-1]["hs300_float_mv_yi"]))
        return 0
    n = merge(rows)
    print("[OK] %s：本次 %d 行，表内共 %d 行，最新 %s"
          % (OUT, len(rows), n, rows[-1]["date"] if rows else "—"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
