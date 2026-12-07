# -*- coding: utf-8 -*-
"""
中信期货席位净空头：写入 data/futures_holding.csv，供看板「股指期货席位」卡使用。

工作模式（自动选择）：
  · CSV 已存在  → 纯 tushare API 增量补缺失交易日（仅标准库，不需要 pandas）
  · CSV 不存在  → 先从本地 parquet bootstrap 历史，再用 API 补缺口
    首次 bootstrap 需要 pandas/pyarrow，用 Futures 环境跑：
      /Users/alpha/Quant/Futures/.venv/bin/python fetch_futures_holding.py

口径（借鉴 maomaoci-a.com / brfg.github.io/etf-tracker）：
  · 席位：中信期货（含 ·中信期货· / ·中信期货(代客)· / ·中信期货（代客）· 三种写法）
  · 品种：IH / IF / IC / IM，同一品种的多合约合并（换月迁移属正常，看品种合计）
  · 净空头 = Σ持卖单 − Σ持买单（手）；正数=净空，负数=净多
  · 某品种当日无记录 → 留空（中金所只披露前 20 会员，不是 0 持仓）

只增不减：按 date 合并，已存在日期不覆盖。
"""
import argparse
import csv
import datetime as dt
import glob
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from fetch_tushare import TS  # noqa: E402

DATA = os.path.join(HERE, "data")
OUT = os.path.join(DATA, "futures_holding.csv")
DEFAULT_SRC = "/Users/alpha/Quant/Database/Futures-data/fut_holding"
FIELDS = ["date", "ih", "if", "ic", "im", "total"]
VAR = ("IH", "IF", "IC", "IM")


def token_of(explicit=None):
    if explicit:
        return explicit
    if os.environ.get("TUSHARE_TOKEN"):
        return os.environ["TUSHARE_TOKEN"]
    p = os.path.join(DATA, "tushare_token.txt")
    with open(p, encoding="utf-8-sig") as f:
        return f.read().strip()


def read_csv():
    if not os.path.exists(OUT):
        return {}
    with open(OUT, encoding="utf-8-sig") as f:
        return {r["date"]: r for r in csv.DictReader(f)}


def write_csv(idx):
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for d in sorted(idx):
            w.writerow({k: idx[d].get(k, "") for k in FIELDS})
    os.replace(tmp, OUT)


def is_zx(broker):
    b = str(broker).replace("（", "(").replace("）", ")").strip()
    return b == "中信期货" or b.startswith("中信期货(")


def net_by_variety(rows):
    """rows: tushare 原始行 → {variety: net}，缺的品种不出现。"""
    agg = {}
    for x in rows:
        if not is_zx(x.get("broker")):
            continue
        v = str(x.get("symbol") or "")[:2]
        if v not in VAR:
            continue
        try:
            lo = float(x.get("long_hld") or 0)
            sh = float(x.get("short_hld") or 0)
        except (TypeError, ValueError):
            continue
        a = agg.setdefault(v, [0.0, 0.0])
        a[0] += lo
        a[1] += sh
    out = {}
    for v, (lo, sh) in agg.items():
        if lo or sh:
            out[v.lower()] = int(round(sh - lo))
    return out


def bootstrap_from_parquet(src):
    """从本地 parquet 取历史（需要 pandas）。返回 {date: {variety: net}}。"""
    import pandas as pd
    frames = []
    for p in sorted(glob.glob(os.path.join(src, "*.parquet"))):
        df = pd.read_parquet(p, columns=["trade_date", "symbol", "broker",
                                         "long_hld", "short_hld"])
        df = df[df["broker"].astype(str).map(is_zx)]
        df = df[df["symbol"].astype(str).str[:2].isin(VAR)]
        if len(df):
            frames.append(df)
    if not frames:
        return {}
    all_ = pd.concat(frames, ignore_index=True)
    all_["variety"] = all_["symbol"].astype(str).str[:2].str.lower()
    for c in ("long_hld", "short_hld"):
        all_[c] = pd.to_numeric(all_[c], errors="coerce").fillna(0.0)
    g = all_.groupby(["trade_date", "variety"])[["long_hld", "short_hld"]].sum().reset_index()
    g["net"] = g["short_hld"] - g["long_hld"]
    out = {}
    for _, r in g.iterrows():
        d = str(r["trade_date"])[:10]
        out.setdefault(d, {})[r["variety"]] = int(round(r["net"]))
    return out


def trading_days(start, end):
    """粗筛交易日（工作日）；非交易日 API 返回空，自然跳过。"""
    d = dt.datetime.strptime(start, "%Y%m%d").date()
    e = dt.datetime.strptime(end, "%Y%m%d").date()
    while d <= e:
        if d.weekday() < 5:
            yield d.strftime("%Y%m%d")
        d += dt.timedelta(days=1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=DEFAULT_SRC, help="bootstrap 用的 parquet 目录")
    ap.add_argument("--start", help="起始日 YYYYMMDD（默认：库内最新日 +1）")
    ap.add_argument("--end", default=dt.date.today().strftime("%Y%m%d"))
    ap.add_argument("--days", type=int, default=10, help="CSV 已存在时的回溯天数")
    ap.add_argument("--no-api", action="store_true", help="只用 parquet，不联网")
    ap.add_argument("--token")
    a = ap.parse_args()

    idx = read_csv()
    # 1) 首次：从 parquet bootstrap
    if not idx:
        try:
            got = bootstrap_from_parquet(a.src)
        except ImportError:
            print("[!] 首次初始化需要 pandas：请用 Futures 环境跑一次")
            print("    /Users/alpha/Quant/Futures/.venv/bin/python %s" % os.path.basename(__file__))
            got = {}
        if got:
            for d, rec in got.items():
                idx[d] = {"date": d, **{k: ("" if k not in rec else rec[k]) for k in
                                        ("ih", "if", "ic", "im")}}
            print("[*] 从 parquet 初始化 %d 个交易日" % len(idx))
        else:
            print("[!] parquet 无数据，将只用 API")

    # 2) API 增量
    added = 0
    if not a.no_api:
        if a.start:
            start = a.start
        elif idx:
            last = max(idx)
            start = (dt.datetime.strptime(last, "%Y-%m-%d")
                     - dt.timedelta(days=a.days)).strftime("%Y%m%d")
        else:
            start = "20200101"
        ts = TS(token_of(a.token))

        def _iso(ymd):
            return ymd[:4] + "-" + ymd[4:6] + "-" + ymd[6:8]

        # 只补库里没有的交易日。缺某个品种是常态（中金所只披前 20 会员），
        # 不能据此反复重取，否则每天白调接口。
        todo = [d for d in trading_days(start, a.end) if _iso(d) not in idx]
        if todo:
            print("[*] API 补 %d 个可能缺失的交易日（%s ~ %s）" % (len(todo), start, a.end))
        for ymd in todo:
            d = ymd[:4] + "-" + ymd[4:6] + "-" + ymd[6:8]
            try:
                r = ts.call("fut_holding", trade_date=ymd, exchange="CFFEX")
            except Exception as e:
                print("[!] %s %s" % (d, str(e)[:120]))
                continue
            rows = TS.rows(r)
            if not rows:
                continue
            got = net_by_variety(rows)
            if not got:
                continue
            rec = {"date": d, **{k: ("" if k not in got else got[k]) for k in
                                 ("ih", "if", "ic", "im")}}
            idx[d] = rec
            added += 1
            time.sleep(0.25)

    for d, rec in idx.items():
        present = [int(rec[k]) for k in ("ih", "if", "ic", "im")
                   if str(rec.get(k, "")).strip() not in ("", "None")]
        rec["total"] = sum(present) if present else ""
    write_csv(idx)
    print("[OK] %s：本次新增 %d 行，表内共 %d 行，最新 %s"
          % (OUT, added, len(idx), max(idx) if idx else "—"))
    return 0


if __name__ == "__main__":
    sys.exit(main())