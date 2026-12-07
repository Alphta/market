# -*- coding: utf-8 -*-
"""
二级市场承接代理（补份额法的盲区）。

份额法看不见"二级市场买入"——那种交易不改变总份额。这里用三个盘口痕迹逼近：

  vol_z   成交额相对前 20 日均值的 z-score（放量）
  prem_up 溢价率环比上升（买盘把价格推高，折价收敛）
  tail_up 尾盘 30 分钟收涨（收盘前有人在接）

score = 3 项命中数。再筛出「score ≥2 且 当日份额净流出」的日子，
这批就是最像"二级承接但份额没动"的样本。

最后用同一套前向收益框架检验：这批日子之后涨不涨。
"""
import os
import statistics as st
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import build as B  # noqa: E402

HORIZONS = (5, 20, 60)


def main():
    uni = B.load_universe()
    series, mkt, dates, streak, cut, splits, warns = B.compute(B.load_daily(), uni)
    didx = {d: i for i, d in enumerate(dates)}
    bench = [1.0]
    for m in mkt:
        bench.append(bench[-1] * (1 + m["px"] / 100.0))
    close = {c: [r["close"] for r in series[c]] for c in series}

    def fwd(c, i, h):
        ci = close[c]
        if i + h >= len(ci):
            return None
        r = (ci[i + h] / ci[i] - 1) * 100
        b = (bench[i + h + 1] / bench[i + 1] - 1) * 100
        return r, r - b

    cands, allpts = [], []
    for c in series:
        ser = series[c]
        for i, r in enumerate(ser):
            if i < 20 or r["tail_share"] <= 0:
                continue
            hist = [x["amount"] for x in ser[i - 20:i]]
            mu = st.mean(hist)
            sd = st.pstdev(hist) or 1e-9
            vz = (r["amount"] - mu) / sd
            pchg = r["premium"] - ser[i - 1]["premium"]
            tu = r["tail_ret"] > 0
            score = int(vz > 1.5) + int(pchg > 0.03) + int(tu)
            allpts.append((r["date"], c, score, r["flow"]))
            # 二级在接、但份额在流出 —— 份额法完全看不见的那类
            if score >= 2 and r["flow"] < 0:
                cands.append((r["date"], c, score, round(r["flow"], 1), round(vz, 1),
                              round(pchg, 3), round(r["tail_ret"], 2)))

    byscore = {}
    for d, c, s, f in allpts:
        byscore.setdefault(s, []).append((d, c))

    print(f"总样本（尾盘可用 {len(allpts)} 个标的天）")
    print(f"{'score':>5s} {'天数':>5s} " + " ".join(f"{h:>7d}日超额" for h in HORIZONS))
    for s in (0, 1, 2, 3):
        pts = byscore.get(s, [])
        line = [f"{s:5d} {len(pts):5d}"]
        for h in HORIZONS:
            xs = [x[1] for x in (fwd(c, didx[d], h) for d, c in pts) if x]
            line.append(f"{st.mean(xs):+6.2f}pp" if xs else "     —")
        print(" ".join(line))

    print(f"\n「二级承接 + 份额净流出」候选 {len(cands)} 个：")
    for x in sorted(cands, key=lambda y: -y[2])[:12]:
        print(f"  {x[0]} {x[1]}  score={x[2]}  份额 {x[3]:+.1f}亿  量z={x[4]:+.1f}  溢价Δ={x[5]:+.3f}  尾盘 {x[6]:+.2f}%")

    for h in HORIZONS:
        xs = [x[1] for x in (fwd(c, didx[d], h) for d, c, *_ in cands) if x]
        if xs:
            print(f"  候选组合 {h:2d} 日：平均超额 {st.mean(xs):+.2f}pp  "
                  f"胜率 {100*sum(1 for v in xs if v > 0)/len(xs):.0f}%  n={len(xs)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
