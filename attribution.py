# -*- coding: utf-8 -*-
"""
信号收益归因：信号出现后 5/20/60 个交易日的 ETF 收益，对比基准与全样本。

事件去重：同一标的在 WINDOW 个交易日内重复触发只算一次（取首次），
否则 11-03 那种一天 7 只齐动、连续多日触发的样本会重复计权。

基准：沪深300 指数同期累计涨幅（取自市场表 px）。

用法： python attribution.py
"""
import csv
import os
import statistics as st
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import build as B  # noqa: E402

WINDOW = 5                      # 事件去重窗口（交易日）
HORIZONS = (5, 20, 60)
TYPES = ["托底·一类", "入场验证", "异常大额·三类", "逆势·二类", "T2吸筹", "弱退出确认"]


def dedupe(events):
    """events: [(date, code)]，同一标的 WINDOW 日内只保留首次"""
    last = {}
    out = []
    for d, c in sorted(events):
        if c in last and last[c] < WINDOW:
            last[c] += 1
            continue
        out.append((d, c))
        last[c] = 1
    return out


def main():
    uni = B.load_universe()
    series, mkt, dates, streak, cut, splits, warns = B.compute(B.load_daily(), uni)
    didx = {d: i for i, d in enumerate(dates)}
    bench_cum = [1.0]
    for m in mkt:
        bench_cum.append(bench_cum[-1] * (1 + m["px"] / 100.0))

    close = {c: [r["close"] for r in series[c]] for c in series}
    # 各标的上市时间不同：close 用标的自身下标，基准用全局日期下标，不能混用
    pos = {c: {r["date"]: i for i, r in enumerate(series[c])} for c in series}

    def fwd(code, d, h):
        ci = close[code]
        i, gi = pos[code].get(d), didx.get(d)
        if i is None or gi is None or i + h >= len(ci) or gi + h + 1 >= len(bench_cum):
            return None
        r = (ci[i + h] / ci[i] - 1) * 100
        b = (bench_cum[gi + h + 1] / bench_cum[gi + 1] - 1) * 100
        return r, b

    # 全样本基准
    base = {}
    for h in HORIZONS:
        vals, exc = [], []
        for c in close:
            for d in pos[c]:
                v = fwd(c, d, h)
                if v:
                    vals.append(v[0])
                    exc.append(v[0] - v[1])
        base[h] = (st.mean(vals), st.mean(exc), len(vals))

    # 按信号类型统计
    rows = []
    print(f"{'信号类型':10s} {'去重后':>5s} {'原始':>5s} " +
          " ".join(f"{h:>6d}日收益 {h:>3d}日超额" for h in HORIZONS))
    for t in TYPES:
        raw = [(r["date"], c) for c in series for r in series[c]
               if any(x == t for x, _ in r["tags"])]
        ev = dedupe(raw)
        line = [f"{t:10s} {len(ev):5d} {len(raw):5d}"]
        rec = {"type": t, "n": len(ev), "raw": len(raw)}
        for h in HORIZONS:
            rs, xs = [], []
            for d, c in ev:
                v = fwd(c, d, h)
                if v:
                    rs.append(v[0])
                    xs.append(v[0] - v[1])
            if rs:
                mr, mx = st.mean(rs), st.mean(xs)
                line.append(f"{mr:+7.2f}%  {mx:+7.2f}pp")
                rec.update({f"ret{h}": round(mr, 2), f"exc{h}": round(mx, 2),
                            f"win{h}": round(100 * sum(1 for x in xs if x > 0) / len(xs), 1)})
            else:
                line.append(f"{'—':>9s} {'—':>9s}")
        rows.append(rec)
        print(" ".join(line))

    print("\n全样本基准（所有标的所有日）：")
    for h in HORIZONS:
        m, mx, n = base[h]
        print(f"  {h:2d} 日：平均 {m:+.2f}%，平均超额 {mx:+.2f}pp，样本 {n}")

    out = os.path.join(HERE, "out", "信号收益归因.csv")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    cols = ["type", "n", "raw"] + [f"{k}{h}" for h in HORIZONS for k in ("ret", "exc", "win")]
    with open(out, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(f"\n[OK] {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
