# -*- coding: utf-8 -*-
"""
抓取 ETF 期权持仓量，计算看涨/看跌持仓比（PCR），用于识别"做市商 gamma 对冲"造成的
机械性现货买入——这是仅凭 ETF 份额 + 期货席位<b>无法</b>区分的情形。

口径：
  · 取 opt_daily 的 oi（持仓量），按标的、按到期月、按 call/put 汇总
  · PCR = Σ put_oi / Σ call_oi
  · PCR 下降 = 看涨持仓相对增加 = 做市商更可能处于短 gamma 状态 → 需买入现货对冲
  · 反过来 PCR 上升 = 看跌持仓增加 = 做市商短 put → 卖出现货对冲

关键防呆（到期污染）：
  期权在每月第四个周三到期，次日 OI 会断崖式下降。直接算日变化会把"合约到期滚出"
  误读成"大额减仓"。因此变化量只统计**同一到期月合约在两日都存在**的部分
  （like-for-like），到期月整体消失的贡献被剔除。
  到期日当天/次日的 like-for-like 变化仍可能为空，留空而不猜。

复用 fetch_skew 的合约缓存 data/_optbasic.json，不额外调用 opt_basic。
用法：
  python fetch_option_oi.py --start 20260101 --end 20261231
"""
import argparse
import csv
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fetch_tushare as F            # noqa: E402
from fetch_skew import load_opt_basic, opt_code_of, DATA  # noqa: E402

OUT = os.path.join(DATA, "option_pcr.csv")
FIELDS = ["date", "code", "call_oi", "put_oi", "pcr",
          "call_oi_chg_lfl", "put_oi_chg_lfl", "pcr_chg_lfl"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="20260101")
    ap.add_argument("--end", default="20261231")
    ap.add_argument("--sleep", type=float, default=0.12, help="每次 API 调用后的间隔秒数")
    a = ap.parse_args()

    tok = open(os.path.join(DATA, "tushare_token.txt"), encoding="utf-8-sig").read().strip()
    ts = F.TS(tok)

    with open(os.path.join(DATA, "etf_universe.csv"), encoding="utf-8-sig") as f:
        uni = [r["code"].strip() for r in csv.DictReader(f) if r.get("code")]
    codes = {opt_code_of(c) for c in uni}
    basic = load_opt_basic(ts, codes)
    if not basic:
        print("[!] 合约缓存为空，请先跑一次 fetch_skew.py")
        return 1
    have = sorted({v["opt"][2:].split(".")[0] for v in basic.values()})
    print(f"[*] 有期权的标的：{have}（{len(basic)} 个合约）")

    with open(os.path.join(DATA, "etf_daily.csv"), encoding="utf-8-sig") as f:
        dates = sorted({r["date"] for r in csv.DictReader(f) if r.get("date")})
    dates = [d for d in dates if a.start <= d.replace("-", "") <= a.end]
    print(f"[*] 待抓 {len(dates)} 个交易日")

    # (date, code, mat) -> {"C": oi, "P": oi}
    agg = {}
    for i, d in enumerate(dates):
        ymd = d.replace("-", "")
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
                code = m["opt"][2:].split(".")[0]
                mat = m["mat"]
                cp = m["cp"]
                try:
                    oi = float(x.get("oi") or 0)
                except (TypeError, ValueError):
                    continue
                rec = agg.setdefault((d, code, mat), {"C": 0.0, "P": 0.0})
                rec[cp] = rec.get(cp, 0.0) + oi
            time.sleep(a.sleep)
        if i % 20 == 0:
            print(f"  {d} 已抓 {len(agg)} 组", flush=True)

    # 按 (code, date) 汇总；变化量只算同到期月两日都在的部分
    by_code = {}
    for (d, code, mat), rec in agg.items():
        by_code.setdefault(code, {}).setdefault(d, {})[mat] = rec

    rows = []
    for code, per_day in by_code.items():
        ds = sorted(per_day)
        prev = None
        for d in ds:
            mats = per_day[d]
            c = sum(v["C"] for v in mats.values())
            p = sum(v["P"] for v in mats.values())
            pcr = (p / c) if c > 0 else None
            dc = dp = dpcr = None
            if prev is not None:
                common = set(mats) & set(prev)
                if common:
                    c0 = sum(prev[m]["C"] for m in common)
                    p0 = sum(prev[m]["P"] for m in common)
                    c1 = sum(mats[m]["C"] for m in common)
                    p1 = sum(mats[m]["P"] for m in common)
                    dc = c1 - c0
                    dp = p1 - p0
                    if c0 > 0 and c1 > 0:
                        dpcr = (p1 / c1) - (p0 / c0)
            rows.append({"date": d, "code": code,
                         "call_oi": round(c, 0), "put_oi": round(p, 0),
                         "pcr": None if pcr is None else round(pcr, 4),
                         "call_oi_chg_lfl": None if dc is None else round(dc, 0),
                         "put_oi_chg_lfl": None if dp is None else round(dp, 0),
                         "pcr_chg_lfl": None if dpcr is None else round(dpcr, 5)})
            prev = mats

    # 全市场合计：按 (date, code, mat) 汇总后再做同到期月比较
    allp = {}
    for (d, code, mat), rec in agg.items():
        t = allp.setdefault(d, {}).setdefault(mat, {"C": 0.0, "P": 0.0})
        t["C"] += rec["C"]
        t["P"] += rec["P"]
    prev = None
    for d in sorted(allp):
        mats = allp[d]
        c = sum(v["C"] for v in mats.values())
        p = sum(v["P"] for v in mats.values())
        pcr = (p / c) if c > 0 else None
        dc = dp = dpcr = None
        if prev is not None:
            common = set(mats) & set(prev)
            if common:
                c0 = sum(prev[m]["C"] for m in common)
                p0 = sum(prev[m]["P"] for m in common)
                c1 = sum(mats[m]["C"] for m in common)
                p1 = sum(mats[m]["P"] for m in common)
                dc, dp = c1 - c0, p1 - p0
                if c0 > 0 and c1 > 0:
                    dpcr = (p1 / c1) - (p0 / c0)
        rows.append({"date": d, "code": "ALL",
                     "call_oi": round(c, 0), "put_oi": round(p, 0),
                     "pcr": None if pcr is None else round(pcr, 4),
                     "call_oi_chg_lfl": None if dc is None else round(dc, 0),
                     "put_oi_chg_lfl": None if dp is None else round(dp, 0),
                     "pcr_chg_lfl": None if dpcr is None else round(dpcr, 5)})
        prev = mats

    rows.sort(key=lambda r: (r["date"], r["code"]))
    tmp = OUT + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: ("" if r.get(k) is None else r[k]) for k in FIELDS})
    os.replace(tmp, OUT)
    print(f"[OK] {OUT}：{len(rows)} 行，覆盖 {len({r['date'] for r in rows})} 个交易日")
    return 0


if __name__ == "__main__":
    sys.exit(main())
