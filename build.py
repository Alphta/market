# -*- coding: utf-8 -*-
"""
国家队资金入场与退出监控系统 v2.0

对应《v2.0 细化手册》：
  一、三层口径拆分（平准 / 战略国资 / 市场化）
  二、标的池扩容至 15 只（含中证 A500 头部三只 + 央企主题三只）
  三、日频份额 + 滚动 60 日 Z-Score 动态阈值 + 三类预警
  四、季报 ≥20% 单一投资者披露的联接基金剥离 + 倒挂法时效约束
  五、盘口微观结构：入场 4 条 / 退出 3 条 双向验证
  六、上游弹药：汇金净发债、SFISF 落地与质押余额
  七、日常 SOP

输入：data/*.csv    输出：dashboard.html + out/*
"""
import csv
import json
import datetime as dt
import html
import math
import os
import re

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
OUT = os.path.join(BASE, "out")

WIN_START = "2026-09-01"
BUILD_VERSION = "v2.2.2"
CHART_N = 500          # 图表只画最近 2 年：6 年数据点挤在 1100px 里没法看
Z_PLOT_RANGE = 8.0     # 图中 Z 轴显示范围（数据仍截尾 ±20，悬浮展示原值）
Z_WIN, Z_MIN_OBS = 60, 20
Z_L1, Z_L3, Z_SUM3 = 2.5, 5.0, 5.0
VR_MIN, DROP_MIN = 2.0, -1.0
TAIL_RATIO = 1.5                  # 尾盘倍率（占比 / 其 20 日均值）
T2_S5, T2_S20, T2_AMT5, T2_AMT20 = 10.0, 15.0, 5.0, 5.0   # T2 趋势通道（绝对值优先）
EXIT_SIZE, EXIT_POS = -15.0, 0.0  # 弱退出规模锁 / 位置锁
MIN_FLOW = {1: 20.0, 2: 3.0}      # 绝对金额下限，避免小体量标的的高 Z 噪音
ENTRY_TAIL, ENTRY_PREM, ENTRY_BASIS, ENTRY_SKEW, ENTRY_NEED = 18.0, 0.10, -5.0, -8.0, 3
ENTRY_PX_MAX = 0.3        # 指数涨跌在此范围内算“平”，不算“涨”（0.3% 对宽基属噪声）
DROP5, DROP20 = -3.0, -6.0   # 一类托底的另一种触发前提：前5日急跌 / 前20日阴跌
EXIT_TAIL, EXIT_PREM, EXIT_Z, EXIT_NEED = 20.0, -0.20, -2.0, 2
EXIT_PREM_NOTE = "折价门槛取 -0.20%：套利来回成本约 10-30bp，5bp 的折价无利可图、不会被抹平，也不构成信息"
FEEDER_EPS = 1.0
SPLIT_WHITELIST = (0.25, 0.5, 1.5, 2.0, 3.0, 4.0)   # 常规折算比例白名单
GROWTH_CODES = {"588000", "159915"}

TIER_NAME = {1: "平准层", 2: "战略国资层", 3: "市场化层"}
TIER_BUCKET = {"汇金": 1, "证金": 1, "国新": 2, "诚通": 2, "社保": 3, "养老金": 3}
BUCKET = {"汇金": "汇金系", "证金": "证金系", "社保": "社保基金",
          "国新": "国资运营", "诚通": "国资运营"}
BUCKET_ORDER = ["汇金系", "证金系", "社保基金", "国资运营"]
BUCKET_COLOR = {"汇金系": "#2f6fde", "证金系": "#17935f", "社保基金": "#d64545",
                "国资运营": "#8b6fd0"}


# ---------------------------------------------------------------- 工具
def clamp(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))


def fmt(v, nd=1, dash="—"):
    return dash if v is None else f"{v:,.{nd}f}"


def pct(v, nd=2, dash="—"):
    return dash if v is None else f"{v:+.{nd}f}%"


def sgn(v, nd=2, dash="—"):
    if v is None:
        return dash
    if abs(v) < 0.5 * 10 ** (-nd):
        return f"{0:.{nd}f}"
    return f"{v:+.{nd}f}"


def cls(v):
    if v is None or abs(v) < 1e-9:
        return ""
    return "up" if v > 0 else "down"


def mvtxt(v):
    if v is None:
        return "—"
    return f"{v/10000:.2f} 万亿" if v >= 10000 else f"{v:,.0f} 亿"


def esc(s):
    return html.escape(str(s))


def nice_ticks(lo, hi, n=5):
    span = hi - lo
    if span <= 0:
        span = abs(lo) or 1.0
    raw = span / max(1, n)
    exp = math.floor(math.log10(raw)) if raw > 0 else 0
    base = raw / (10 ** exp)
    for m in (1.0, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0):
        if base <= m:
            step = m * (10 ** exp)
            break
    else:
        step = 10 ** (exp + 1)
    ticks, v = [], math.ceil(lo / step - 1e-9) * step
    while v <= hi + 1e-9:
        ticks.append(v)
        v += step
    return ticks


def d6(d):
    """'2024-11-14' → '241114'（悬停数据里日期压 4 字符/点，前端再补回）。"""
    return d[2:4] + d[5:7] + d[8:10]


def seg_path(xs, ys, color, width, opacity=None):
    """折线：一条 <path> 画完整序列。

    早期版本逐段输出 <line>，每个点带 6 个属性名，1000 个点就 150KB；
    合成 path 后同样的点只占约 1/14 体积，画面与坐标完全一致。
    """
    if len(xs) < 2:
        return ""
    op = f' opacity="{opacity}"' if opacity is not None else ""
    d = f"M{xs[0]:.1f} {ys[0]:.1f}" + "".join(
        f"L{xs[i]:.1f} {ys[i]:.1f}" for i in range(1, len(xs)))
    return (f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{width}" '
            f'stroke-linecap="round" stroke-linejoin="round"{op}/>')


def median(xs):
    s = sorted(xs)
    n = len(s)
    if not n:
        return 0.0
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0


def robust_z(vals, win=Z_WIN, minobs=Z_MIN_OBS):
    """稳健 Z：中位数 + 1.4826×MAD（方案 A），窗口截至**前一日**，不含当日。

    当日极值若参与自身的中位数/MAD 计算，会把标尺抬高、削弱异常度；
    定位是"相对历史的异常程度"，历史就不该包含被检验的那一天。
    """
    out = []
    for i in range(len(vals)):
        w = vals[max(0, i - win):i]
        if len(w) < minobs:
            out.append(None)
            continue
        med = median(w)
        mad_scale = 1.4826 * median([abs(x - med) for x in w])

        s = sorted(w)
        k = max(1, int(len(s) * 0.025))
        ws = s[k:len(s) - k] or s
        mu = sum(ws) / len(ws)
        sig = (sum((x - mu) ** 2 for x in ws) / len(ws)) ** 0.5

        scale = mad_scale if mad_scale >= 0.6 * sig else sig
        if scale <= 1e-9:
            out.append(None)
        else:
            out.append(max(-20.0, min(20.0, (vals[i] - med) / scale)))   # 截尾 ±20
    return out


def qlabel(p):
    q = (int(p[5:7]) - 1) // 3 + 1
    return f"{p[2:4]}Q{q}"


def qidx(p):
    return int(p[:4]) * 4 + (int(p[5:7]) - 1) // 3


def dparse(s):
    return dt.date(int(s[:4]), int(s[5:7]), int(s[8:10]))


def listed(u, day):
    """该标的是否在 day 当天处于上市状态（避免上市前被算成"缺失"）。"""
    ld, dd = u.get("list_date") or "", u.get("delist_date") or ""
    if ld and day < ld:
        return False
    if dd and day > dd:
        return False
    return True


def week_key(d):
    y, w, _ = dt.date.fromisoformat(d).isocalendar()
    return (y, w)


# ---------------------------------------------------------------- 载入
def load_universe():
    uni = {}
    with open(os.path.join(DATA, "etf_universe.csv"), encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            uni[r["code"].strip()] = {
                "name": r["name"].strip(),
                "group": r["group"].strip(),
                "tier": int(r["tier"]),
                "theme": (r.get("theme") or "").strip(),
                "future": (r.get("future") or "").strip(),
                "list_date": (r.get("list_date") or "").strip(),
                "delist_date": (r.get("delist_date") or "").strip(),
                "note": (r.get("note") or "").strip(),
            }
    return uni


def data_mode():
    """按 tail 覆盖率判来源：演示数据每行都有尾盘，真实取数只有最近几十天有。"""
    p = os.path.join(DATA, "etf_daily.csv")
    if not os.path.exists(p):
        return "empty"
    tot = hit = 0
    with open(p, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            tot += 1
            if (r.get("tail_share") or "").strip() not in ("", "0", "0.0"):
                hit += 1
    if tot == 0:
        return "empty"
    return "demo" if hit / tot > 0.9 else "real"


def load_daily():
    rows = []
    with open(os.path.join(DATA, "etf_daily.csv"), encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            b = (r.get("basis_chg") or "").strip()
            sk = (r.get("skew_chg") or "").strip()
            rows.append({
                "date": r["date"].strip(),
                "code": r["code"].strip(),
                "name": r["name"].strip(),
                "shares": float(r["shares_yi"]),
                "nav": float(r["nav"]),
                "close": float(r["close"]),
                "amount": float(r["amount_yi"]),
                "px": float(r["index_pct"]),
                "low": float(r.get("low_pct") or r["index_pct"]),
                "premium": float(r["premium_pct"]),
                "tail_share": float(r.get("tail_share") or 0),
                "tail_ret": float(r.get("tail_ret") or 0),
                "basis": float(b) if b else None,
                "basis_ann": float(r["basis_ann"]) if (r.get("basis_ann") or "").strip() else None,
                "skew": float(sk) if sk else None,
            })
    rows.sort(key=lambda x: (x["date"], x["code"]))
    return rows


def load_float_mv():
    """沪深300流通市值（亿元，Tushare index_dailybasic.float_mv）。缺文件/缺行时返回空字典。"""
    p = os.path.join(DATA, "market_float_mv.csv")
    out = {}
    if not os.path.exists(p):
        return out
    with open(p, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            d = (r.get("date") or "").strip()
            v = (r.get("hs300_float_mv_yi") or "").strip()
            if not d or not v:
                continue
            try:
                out[d] = float(v)
            except ValueError:
                continue
    return out


def load_futures_holding():
    """中信期货席位净空头（手）。仅当日及之前可见，缺失留空不猜。"""
    p = os.path.join(DATA, "futures_holding.csv")
    out = {}
    if not os.path.exists(p):
        return out
    with open(p, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            d = (r.get("date") or "").strip()
            if not d:
                continue
            rec = {}
            for c in ("ih", "if", "ic", "im", "total"):
                v = (r.get(c) or "").strip()
                if v:
                    try:
                        rec[c] = float(v)
                    except ValueError:
                        pass
            out[d] = rec
    return out


def load_option_pcr():
    """期权持仓 PCR（同到期月口径）。缺失返回空字典，卡片自动降级。"""
    p = os.path.join(DATA, "option_pcr.csv")
    out = {}
    if not os.path.exists(p):
        return out
    with open(p, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            d = (r.get("date") or "").strip()
            if not d:
                continue
            rec = out.setdefault(d, {})
            def _f(k):
                v = (r.get(k) or "").strip()
                try:
                    return float(v) if v else None
                except ValueError:
                    return None
            rec[(r.get("code") or "").strip()] = {
                "call": _f("call_oi"), "put": _f("put_oi"), "pcr": _f("pcr"),
                "call_chg": _f("call_oi_chg_lfl"), "put_chg": _f("put_oi_chg_lfl"),
                "pcr_chg": _f("pcr_chg_lfl"),
            }
    return out


def load_holders(path=None):
    p = path or os.path.join(DATA, "etf_holders.csv")
    if not os.path.exists(p):
        return []
    out = []
    with open(p, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            out.append({"etf": r["etf_code"].strip(), "period": r["period"].strip(),
                        "holder": r["holder"].strip(), "shares": float(r["shares_yi"]),
                        "ratio": float(r["ratio_pct"]), "kind": r["kind"].strip(),
                        "identity": (r.get("identity_status") or "unverified").strip(),
                        "period_end": (r.get("anchor_period_end") or r["period"]).strip(),
                        "published_at": (r.get("published_at") or "").strip(),
                        "available_at": (r.get("available_at") or r.get("published_at") or "").strip(),
                        "source": (r.get("source_url") or "").strip()})
    return out


def load_reports(path=None):
    """股票 × 报告期 的披露表：code -> {period: available_at}"""
    p = path or os.path.join(DATA, "stock_reports.csv")
    if not os.path.exists(p):
        return {}
    out = {}
    with open(p, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            out.setdefault(r["code"].strip(), {})[r["period"].strip()] = \
                (r.get("available_at") or "").strip()
    return out


def load_stocks(path=None):
    p = path or os.path.join(DATA, "stock_holdings.csv")
    if not os.path.exists(p):
        return []
    out = []
    with open(p, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            out.append({"period": r["period"].strip(), "code": r["code"].strip(),
                        "name": r["name"].strip(), "industry": (r.get("industry") or "").strip(),
                        "htype": r["holder_type"].strip(), "holder": (r.get("holder") or "").strip(),
                        "shares": float(r["shares_yi"]), "ratio": float(r["float_ratio"]),
                        "price": float(r["price"]),
                        "published_at": (r.get("published_at") or "").strip(),
                        "available_at": (r.get("available_at") or "").strip(),
                        "source": (r.get("source_url") or "").strip()})
    return out


# ---------------------------------------------------------------- ETF 指标

def apply_split(ser, i, k):
    """把 i 之前的行复权到折算后的单位：份额×k、净值÷k、价格÷k。

    份额与净值的切换日固定为 i，但挂牌价格可能早/晚一天，用价格跳变幅度判断：
    若价格当天已经从旧单位跳到新单位（约 1/k 倍），则只需复权 i 之前；否则连 i 一起复权。
    """
    for j in range(i):
        ser[j]["shares"] *= k
        ser[j]["nav"] /= k
    close_on_i = False
    if i > 0 and ser[i - 1]["close"]:
        r = ser[i]["close"] / ser[i - 1]["close"]
        close_on_i = abs(r - 1.0 / k) <= 0.05 / k
    upto = i - 1 if close_on_i else i
    for j in range(upto + 1):
        ser[j]["close"] /= k


def compute(rows, universe):
    all_dates = sorted({r["date"] for r in rows})
    dpos = {d: i for i, d in enumerate(all_dates)}
    series = {}
    splits = {}
    warnings = []
    for r in rows:
        series.setdefault(r["code"], []).append(r)

    for code, ser in series.items():
        ser.sort(key=lambda x: x["date"])
        _lvl = [1.0]
        for _r in ser:
            _lvl.append(_lvl[-1] * (1 + _r["px"] / 100))
        # ---- 前置防呆：份额拆分/合并折算清洗（v2.2.2）
        for i in range(1, len(ser)):
            s0, s1 = ser[i - 1]["shares"], ser[i]["shares"]
            n0, n1 = ser[i - 1]["nav"], ser[i]["nav"]
            if not s0 or not n0:
                continue
            rs, rn = s1 / s0, n1 / n0
            if abs(rs * rn - 1) > 0.05:
                continue
            near = [k for k in SPLIT_WHITELIST if abs(rs - k) <= 0.05 * k]
            if near:
                k = min(near, key=lambda x: abs(rs - x))
                apply_split(ser, i, k)
                ser[i]["split"] = k
                ser[i]["split_zero"] = True
                splits.setdefault(code, []).append((ser[i]["date"], k))
                warnings.append({"code": code, "date": ser[i]["date"], "rs": None,
                                 "level": "info",
                                 "msg": f"白名单比例 {k:g} 拆分复权，当日净申购已置零（白名单）"})
            elif abs(rs - 1) >= 0.10 and abs(rs * rn - 1) <= 0.02:
                # 非整数折算：用观测比例复权，残差 <0.5%（当日真实申赎），比留断点好得多。
                k = rs
                apply_split(ser, i, k)
                ser[i]["split"] = k
                ser[i]["split_est"] = True
                ser[i]["split_zero"] = True
                splits.setdefault(code, []).append((ser[i]["date"], k))
                warnings.append({"code": code, "date": ser[i]["date"], "rs": rs, "level": "info",
                                 "msg": f"按观测比例 {k:.4f} 复权（估算，非白名单）"})

        for i, r in enumerate(ser):
            prev = ser[i - 1] if i > 0 else None
            r["d_shares"] = r["shares"] - prev["shares"] if prev else 0.0
            # 折算日显式置零，不依赖复权后差值自然归零
            r["flow"] = 0.0 if r.get("split_zero") else (r["d_shares"] * r["nav"] if prev else 0.0)
            # 跳空日：份额差跨了多天，直接置零，避免两周的流量压到一天里把 Z 顶爆
            if prev and dpos.get(r["date"], 0) - dpos.get(prev["date"], 0) > 1:
                r["flow"] = 0.0
                r["gap"] = True
            r["nav_chg"] = (r["nav"] / prev["nav"] - 1) * 100 if prev else 0.0
            # 折算复权会改动 close/nav，溢价必须重算，不能沿用 CSV 原值
            if r["nav"]:
                r["premium"] = (r["close"] - r["nav"]) / r["nav"] * 100
            # 数据质量哨兵：只拦"任何合法行情都不可能"的值。
            # 跨序列比较（ETF 低点 vs 指数涨跌）在 20% 涨跌幅品种上会误报，不能用。
            if abs(r["px"]) > 22 or abs(r["low"]) > 30 or abs(r["premium"]) > 10:
                warnings.append({"code": code, "date": r["date"], "rs": None, "level": "action",
                                 "msg": f"数值越界（涨跌{r['px']:.1f}% 低点{r['low']:.1f}% "
                                        f"溢价{r['premium']:.1f}%），疑似单位或口径错"})
        z = robust_z([r["flow"] for r in ser])
        for i, r in enumerate(ser):
            r["z"] = z[i]
            win = ser[max(0, i - 19):i + 1]
            r["amt_ma20"] = (sum(x["amount"] for x in win) / len(win)) if len(win) >= 5 else None
            r["vr"] = (r["amount"] / r["amt_ma20"]) if r["amt_ma20"] else None
            tw = ser[max(0, i - 19):i + 1]
            tma = sum(x["tail_share"] for x in tw) / len(tw) if len(tw) >= 5 else None
            r["tail_ratio"] = (r["tail_share"] / tma) if tma else None
            r["ret5"] = ((r["nav"] / ser[i - 5]["nav"] - 1) * 100) if i >= 5 else 0.0
            r["z3"] = sum(x["z"] for x in ser[max(0, i - 2):i + 1]
                          if x["z"] is not None) if i >= 2 else 0.0
            r["nav3"] = (r["nav"] / ser[max(0, i - 2)]["nav"] - 1) * 100 if i >= 2 else 0.0
            r["cum3"] = sum(x["flow"] for x in ser[max(0, i - 2):i + 1])
            r["tier"] = universe[code]["tier"]

            w = 1.0
            tags = []
            if r.get("split"):
                tags.append((f"折算×{r['split']:g}", "t-dim"))
            if code in GROWTH_CODES and r["premium"] < 0 and r["flow"] > 0:
                w = 0.5
                tags.append(("成长降权", "t-dim"))
            if r["tier"] == 1:
                _p5 = (_lvl[i] / _lvl[i - 5] - 1) * 100 if i >= 5 else None
                _p20 = (_lvl[i] / _lvl[i - 20] - 1) * 100 if i >= 20 else None
                r["p5"], r["p20"] = _p5, _p20
                # 急跌或阴跌之后的大额承接：当天可能已经反弹，日内低点未破 1%
                _dropped = ((_p5 is not None and _p5 <= DROP5) or
                            (_p20 is not None and _p20 <= DROP20))
                if (r["z"] is not None and r["z"] >= Z_L1 and r["vr"] and
                        r["vr"] >= VR_MIN and (r["low"] <= DROP_MIN or _dropped)
                        and r["flow"] >= MIN_FLOW[1]):
                    tags.append(("托底·一类", "t-critical"))
                    r["lvl1"] = True
                    r["lvl1_low"] = r["low"] <= DROP_MIN
                    r["lvl1_dropped"] = bool(_dropped)
                if r["z"] is not None and r["z"] >= Z_L3 and r["flow"] >= MIN_FLOW[1]:
                    tags.append(("异常大额·三类", "t-extreme"))
                if (i >= 2 and all(ser[j]["px"] < 0 for j in range(i - 2, i + 1))
                        and all(ser[j]["flow"] > 0 for j in range(i - 2, i + 1))
                        and r["cum3"] >= 30
                        and sum(ser[j]["z"] or 0 for j in range(i - 2, i + 1)) >= Z_SUM3):
                    tags.append(("逆势·二类", "t-warn"))
            elif r["tier"] == 2:
                r["p5"] = r["p20"] = None
                s5 = (r["shares"] / ser[i - 5]["shares"] - 1) * 100 if i >= 5 else None
                s20 = (r["shares"] / ser[i - 20]["shares"] - 1) * 100 if i >= 20 else None
                a5 = sum(x["flow"] for x in ser[max(0, i - 4):i + 1]) if i >= 4 else 0.0
                a20 = sum(x["flow"] for x in ser[max(0, i - 19):i + 1]) if i >= 19 else 0.0
                # 增幅与绝对额必须同时达标，且用同一窗口：小基金靠百分比误报太多
                ok5 = s5 is not None and s5 >= T2_S5 and a5 >= T2_AMT5
                ok20 = s20 is not None and s20 >= T2_S20 and a20 >= T2_AMT20
                if ok5 or ok20:
                    tags.append(("T2吸筹", "t-l2"))
            if r["px"] > 0.4 and r["vr"] and r["vr"] >= 1.5 and r["premium"] <= EXIT_PREM:
                pass          # 单条不计信号，需与退出矩阵合并判定
            r["tags"] = tags
            r["w"] = w
            sc = 0.0
            if r["flow"] > 0 and r["z"] is not None and r["z"] > 0:
                sc = 40 * clamp(r["z"] / Z_L3)
                if r["vr"]:
                    sc += 30 * clamp((r["vr"] - 1) / 1.0)
                sc += 30 * clamp(-r["px"] / 2.0)
            r["score"] = round(sc * w, 0)

            # 盘口：尾盘方向 + 动态分母降级
            # 尾盘数据缺失（tail_share=0）时该因子不计入，否则会伪装成"有效但未命中"
            has_tail = r["tail_ratio"] is not None and r["tail_share"] > 0
            r["has_tail"] = has_tail
            tail_hot = has_tail and r["tail_ratio"] >= TAIL_RATIO
            rebound = (r["px"] - r["low"]) >= 0.8
            tail_support = tail_hot and (r["tail_ret"] >= 0 or rebound)
            tail_press = tail_hot and r["tail_ret"] < 0

            # 只把 ETF 级证据计入判定：尾盘、溢价。
            # 基差/偏度是市场级变量（同一期货品种下多只 ETF 取值完全相同），
            # 计入有效项等于把 1 个变量重复算成 7 份证据，故只作背景参考。
            fac = []
            if has_tail:
                fac.append(("tail", tail_support and r["px"] <= ENTRY_PX_MAX))
            fac.append(("prem", r["premium"] >= ENTRY_PREM))
            r["mkt_ref"] = {
                "basis": None if r["basis"] is None else r["basis"] <= ENTRY_BASIS,
                "skew": None if r["skew"] is None else r["skew"] <= ENTRY_SKEW,
            }
            valid = len(fac)
            hits = sum(1 for _, v in fac if v)
            need = 2 if valid == 2 else None
            ok = need is not None and hits >= need
            r["efac"] = dict(fac)
            r["entry"], r["evalid"], r["eneed"], r["eok"] = hits, valid, need, ok
            r["efac"] = dict(fac)
            r["tail_support"], r["tail_press"] = tail_support, tail_press

            # 退出形态：两项盘口 + 当日 Z（T+1 早间随 T 日份额一并可得，无未来数据）
            x1 = r["px"] > 0.4 and (r["vr"] or 0) >= 1.5 and r["premium"] <= EXIT_PREM
            x2 = tail_press
            xz = r["z"] is not None and r["z"] <= EXIT_Z
            x = [x1, x2, xz]
            r["x"] = x
            r["exit"] = sum(1 for y in x if y)
            # 确认日与前一日都需 shape：exit≥2/3 且含 Z≤-2
            shape = r["exit"] >= EXIT_NEED and xz
            r["shape"] = shape

            # 阶段一（T 日 14:30-15:00）：只出观察，不含 Z
            if x1 and x2 and r["ret5"] > EXIT_POS:
                r["tags"].append(("疑似弱退出", "t-observe"))
            # 阶段二（T+1 08:45）：连续 2 日形态 + 规模锁；结果回写 T 日行
            if shape and i > 0 and ser[i - 1].get("shape"):
                two = r["flow"] + ser[i - 1]["flow"]
                size_ok = two <= EXIT_SIZE
                if not size_ok and i >= 2 and ser[i - 2]["shares"]:
                    size_ok = (ser[i - 2]["shares"] - r["shares"]) / ser[i - 2]["shares"] * 100 >= 1.5
                if size_ok and r["ret5"] > EXIT_POS:
                    r["tags"].append(("弱退出确认", "t-exit"))
                    # 真实确认时间戳＝下一交易日盘前；当日尚不可知，故可能为空
                    r["confirmed_at"] = ser[i + 1]["date"] if i + 1 < len(ser) else None
            # T2 没有对应基准指数（bench_of 会回落到沪深300），盘口因子不可比，不参与入场判定
            if r["eok"] and r["tier"] == 1:
                r["tags"].append(("入场验证", "t-enter"))

    # 按 (date, code) 建索引：个别标的缺数据不再整行丢失，也不依赖位置下标
    by_date = {}
    for r in rows:
        by_date.setdefault(r["date"], {})[r["code"]] = r
    dates = sorted(by_date)
    # 真实数据才会有的坑：某只标的缺一天，当日 flow 就跨了多日、Z 会被放大。
    # 用全局交易日历判断"是否跳空"，这样节假日不会被误报。
    dpos = {d: i for i, d in enumerate(dates)}
    gaps = 0
    for code, ser in series.items():
        for i in range(1, len(ser)):
            a, b = ser[i - 1]["date"], ser[i]["date"]
            if dpos.get(b, 0) - dpos.get(a, 0) > 1:
                gaps += 1
                if gaps <= 5:
                    warnings.append({"code": code, "date": b, "rs": None, "level": "info",
                                     "msg": f"该标的缺 {dpos[b]-dpos[a]-1} 个交易日，当日净申购已置零（补零延展）"})
    if gaps > 5:
        warnings.append({"code": "-", "date": dates[-1], "rs": None, "level": "info",
                         "msg": f"另有 {gaps-5} 处标的级跳空未逐条列出"})
    l1 = [c for c in universe if universe[c]["tier"] == 1]
    l2 = [c for c in universe if universe[c]["tier"] == 2]
    core = [c for c in ("510300", "510310", "510330", "159919", "510050") if c in series]
    BENCH = "510300"

    def dsum(day, codes, key):
        return sum(day[c][key] for c in codes if c in day)

    mkt = []
    for d in dates:
        day = by_date[d]
        if BENCH in day:
            px = day[BENCH]["px"]
        else:
            px = median([day[c]["px"] for c in day])
        exp_all = sum(1 for c in universe if listed(universe[c], d))
        exp_core = sum(1 for c in core if listed(universe[c], d))
        act_all = sum(1 for c in day if c in universe and listed(universe[c], d))
        act_core = sum(1 for c in core if c in day)
        mkt.append({"date": d,
                    "flow1": dsum(day, l1, "flow"), "flow2": dsum(day, l2, "flow"),
                    "flow_core": dsum(day, core, "flow"),
                    "flow": dsum(day, l1, "flow") + dsum(day, l2, "flow"),
                    "amount": dsum(day, list(day), "amount"),
                    "shares1": dsum(day, l1, "shares"),
                    "aum": sum(day[c]["shares"] * day[c]["nav"] for c in l1 if c in day),
                    "px": px,
                    "n_pos": sum(1 for c in day if day[c]["flow"] > 0),
                    "n": act_all, "n_all": exp_all,
                    "core_n": act_core, "core_all": exp_core,
                    "missing": sorted(c for c in universe
                                      if listed(universe[c], d) and c not in day),
                    "is_complete": (act_all == exp_all) and (act_core == exp_core)})

    # Z / 分位 / 预警只吃完整日：不完整日的合计只用于展示，绝不进统计
    comp = [i for i, m in enumerate(mkt) if m["is_complete"]]
    zs = robust_z([mkt[i]["flow1"] for i in comp])
    for k, i in enumerate(comp):
        mkt[i]["z1"] = zs[k]
    for i, m in enumerate(mkt):
        if not m["is_complete"]:
            m["z1"] = None
        m["breadth"] = m["n_pos"] / max(1, m["n"])
        if m["is_complete"] and m["z1"] and m["z1"] > 0:
            sc = 40 * clamp(m["z1"] / Z_L3) + 30 * clamp(-m["px"] / 2.0) \
                 + 30 * clamp((m["breadth"] - 0.5) / 0.5)
        else:
            sc = 0.0
        m["score"] = round(sc, 0) if m["is_complete"] else None
        if m["is_complete"]:
            m["lvl"] = 3 if (m["z1"] or 0) >= Z_L3 else (
                1 if ((m["z1"] or 0) >= Z_L1 and m["px"] <= DROP_MIN) else 0)
        else:
            m["lvl"] = None

    lvl_ = 4200.0
    for i, m in enumerate(mkt):
        lvl_ *= (1 + (m["px"] / 100.0 if i else 0.0))
        m["index"] = lvl_

    # 近一年前 1% 分位：逐日滚动、只用当日之前的完整日，样本不足则不可判断
    for i, m in enumerate(mkt):
        if not m["is_complete"]:
            m["core_cut"] = None
            m["core_pctl_break"] = None
            continue
        hist = [mkt[j]["flow_core"] for j in range(max(0, i - 252), i)
                if mkt[j]["is_complete"]]
        if len(hist) >= 60:
            s = sorted(hist)
            cut = s[min(len(s) - 1, int(len(s) * 0.99))]
            m["core_cut"] = cut
            m["core_pctl_break"] = m["flow_core"] >= cut
        else:
            m["core_cut"] = None
            m["core_pctl_break"] = None
    cut99 = mkt[-1]["core_cut"] if mkt and mkt[-1]["core_cut"] is not None else 0.0

    streak = 0
    for m in reversed(mkt):
        if m["is_complete"] and m["flow1"] > 0:
            streak += 1
        else:
            break

    # 系统级广度闸门：同日至少 2 只 T1 达标，且 300/500/A500/50 至少占 1 只
    core_group = {"510300", "510310", "510330", "159919",
                  "563360", "159352", "512050", "510050"}
    ok_by_date = {}
    for code in series:
        for r in series[code]:
            if r["tier"] == 1 and r.get("lvl1"):
                ok_by_date.setdefault(r["date"], []).append(code)
    for m in mkt:
        lst = ok_by_date.get(m["date"], [])
        m["gate_n"] = len(lst)
        m["gate_core"] = any(c in core_group for c in lst)
        m["gate_ok"] = len(lst) >= 2 and m["gate_core"]

    return series, mkt, dates, streak, cut99, splits, warnings


# ---------------------------------------------------------------- 宏观力度面板
def compute_force(mkt, series, universe, mv):
    """存量/流量/结构三维日频指标，统一换算为 252 日分位。

    前缀稳定：
      · 每个交易日的分位只用「截至前一日」的历史值（与 core_pctl_break 同口径）
      · 流量窗口只累积 is_complete=True 的交易日（不完整日不进统计）
      · 流通市值缺失则该日相应字段留空，不猜测、不前向填充
    """
    head4 = [c for c in ("510300", "510310", "510330", "159919") if c in series]
    l1 = [c for c in universe if universe[c]["tier"] == 1]
    pos = {c: {r["date"]: r for r in series[c]} for c in series}

    out, flows = [], []
    for m in mkt:
        d, cap = m["date"], mv.get(m["date"])
        rec = {"date": d, "cap": cap}
        h4 = [pos[c][d] for c in head4 if d in pos.get(c, {})]
        a1 = [pos[c][d] for c in l1 if d in pos.get(c, {})]
        rec["head_aum"] = sum(r["shares"] * r["nav"] for r in h4) if h4 else None
        rec["l1_aum"] = sum(r["shares"] * r["nav"] for r in a1) if a1 else None
        rec["head_pct"] = (rec["head_aum"] / cap * 100.0) if (h4 and cap) else None
        rec["l1_pct"] = (rec["l1_aum"] / cap * 100.0) if (a1 and cap) else None
        # 集中度用规模而不是份额：份额会被各标的不同的折算因子回溯复权，
        # 用份额做比例会随"未来观测到的拆分"漂移，破坏前缀稳定；规模(份额×净值)对复权不变。
        rec["cr4"] = (rec["head_aum"] / rec["l1_aum"] * 100.0) \
            if (rec["head_aum"] and rec["l1_aum"]) else None
        if m["is_complete"]:
            flows.append(m["flow1"])
        for w in (5, 20):
            win = flows[-w:] if len(flows) >= w else []
            rec["f%d" % w] = sum(win) if win else None
            rec["bp%d" % w] = (sum(win) / cap * 10000.0) if (win and cap) else None
        out.append(rec)

    keys = ("head_pct", "l1_pct", "bp5", "bp20", "cr4")
    for i, rec in enumerate(out):
        for k in keys:
            v = rec.get(k)
            hist = [out[j][k] for j in range(max(0, i - 252), i)
                    if out[j].get(k) is not None]
            rec[k + "_q"] = (100.0 * sum(1 for x in hist if x <= v) / len(hist)) \
                if (v is not None and len(hist) >= 60) else None
    return out


def compute_futures_panel(mkt, hold):
    """期货席位面板：四品种净空头 + 252 日分位（只用当日之前）。"""
    out = []
    for m in mkt:
        d = m["date"]
        rec = {"date": d}
        h = hold.get(d, {})
        for c in ("ih", "if", "ic", "im", "total"):
            rec[c] = h.get(c)
        out.append(rec)
    for i, rec in enumerate(out):
        for c in ("ih", "if", "ic", "im", "total"):
            v = rec.get(c)
            hist = [out[j][c] for j in range(max(0, i - 252), i)
                    if out[j].get(c) is not None]
            rec[c + "_q"] = (100.0 * sum(1 for x in hist if x <= v) / len(hist)) \
                if (v is not None and len(hist) >= 60) else None
    return out


def compute_divergence(mkt, futpanel, series, universe, pcr, win=5):
    """资金流证据组合：把三个独立数据源对齐，并标出「无法排除的机械性解释」。

    flow_w  = 最近 win 日第一层净申购合计（亿元）
    dshort_w= 中信期货四品种合计净空头的 win 日变化（手），正=加空
    prem_w  = 第一层 ETF 的 win 日平均溢价（%），>0 存在申购套利动机
    call_w / put_w = 期权持仓（同到期月口径）win 日累计变化（张）

    重要：三个序列都是"全体参与者合计"，无法识别单一主体的意图。
    份额增加至少有四种来源，其中三种与看多无关：
      ① 方向性买入
      ② 申购套利（溢价 → 授权参与者申购 + 空期货锁价）
      ③ 做市商 gamma 对冲（市场买 call → 做市商短 gamma → 买现货对冲）
      ④ 联接基金申购（散户借道）
    因此本函数只给"证据强弱"，不给"看多/看空"结论。
    窗口只向前看，前缀稳定。
    """
    fmap = {r["date"]: r for r in futpanel}
    l1 = [c for c in universe if universe[c]["tier"] == 1]
    pos = {c: {r["date"]: r for r in series[c]} for c in series}
    out = []
    for i, m in enumerate(mkt):
        d = m["date"]
        rec = {"date": d}

        flows = [mkt[j]["flow1"] for j in range(max(0, i - win + 1), i + 1)]
        rec["flow_w"] = sum(flows) if len(flows) == win else None

        p_short = fmap.get(mkt[i - win]["date"], {}).get("total") if i >= win else None
        cur_short = fmap.get(d, {}).get("total")
        rec["short"] = cur_short
        rec["dshort_w"] = (cur_short - p_short) if (p_short is not None and cur_short is not None) else None

        # 溢价：第一层各标的 5 日均值的简单平均
        prem = []
        for k in range(max(0, i - win + 1), i + 1):
            dd = mkt[k]["date"]
            vals = [pos[c][dd]["premium"] for c in l1 if dd in pos.get(c, {})]
            if vals:
                prem.append(sum(vals) / len(vals))
        rec["prem_w"] = (sum(prem) / len(prem)) if len(prem) == win else None

        # 期权持仓：同到期月口径的累计变化，规避到期滚出
        cw = pw = 0.0
        ok = 0
        for k in range(max(0, i - win + 1), i + 1):
            r = pcr.get(mkt[k]["date"], {}).get("ALL")
            if r and r.get("call_chg") is not None and r.get("put_chg") is not None:
                cw += r["call_chg"]
                pw += r["put_chg"]
                ok += 1
        if ok == win:
            rec["call_w"], rec["put_w"] = cw, pw
        else:
            rec["call_w"] = rec["put_w"] = None

        # 观察象限（只描述现象，不推断意图）
        fw, ds = rec["flow_w"], rec["dshort_w"]
        if fw is None or ds is None:
            rec["quad"] = None
        elif fw > 0 and ds > 0:
            rec["quad"] = "in_up"
        elif fw > 0:
            rec["quad"] = "in_dn"
        elif ds > 0:
            rec["quad"] = "out_up"
        else:
            rec["quad"] = "out_dn"

        # 机械性解释清单 + 证据强弱
        mech = []
        if fw is not None:
            pw_ = rec.get("prem_w")
            cw_, pw2 = rec.get("call_w"), rec.get("put_w")
            # 溢价门槛 0.10%：与系统既有口径一致（套利来回成本约 10-30bp），
            # 低于成本的溢价不构成套利动机，不能据此降级证据。
            if pw_ is not None and pw_ > 0.10:
                mech.append("申购套利")
            # call 持仓增而 put 不增（或增得慢）＝期权端偏 call，做市商更可能短 gamma
            if cw_ is not None and cw_ > 0 and (pw2 is None or pw2 <= 0 or cw_ > 1.5 * pw2):
                mech.append("gamma对冲")
            if ds is not None and ds > 0:
                mech.append("对冲/锁价")
        rec["mech"] = mech
        if fw is None or ds is None:
            rec["grade"] = None
        elif not mech:
            rec["grade"] = "strong"
        elif len(mech) == 1:
            rec["grade"] = "mid"
        else:
            rec["grade"] = "weak"
        out.append(rec)
    return out


def compute_aum_attribution(series, universe, mkt):
    """规模变化归因：ΔAUM = Δ份额×当日净值 + 前日份额×Δ净值（严格恒等）。

    份额贡献对应真金白银申赎，价格贡献对应净值涨跌；只取两日都在的标的，
    避免缺标的日的规模跳变被误算成资金流。前缀稳定。
    """
    l1 = [c for c in universe if universe[c]["tier"] == 1]
    pos = {c: {r["date"]: r for r in series[c]} for c in series}
    out, prev = [], None
    for m in mkt:
        d = m["date"]
        cur = {c: pos[c][d] for c in l1 if d in pos.get(c, {})}
        aum = sum(r["shares"] * r["nav"] for r in cur.values())
        rec = {"date": d, "aum": aum, "is_complete": m["is_complete"]}
        if prev is not None:
            common = set(cur) & set(prev)
            if common:
                a0 = sum(prev[c]["shares"] * prev[c]["nav"] for c in common)
                a1 = sum(cur[c]["shares"] * cur[c]["nav"] for c in common)
                se = sum((cur[c]["shares"] - prev[c]["shares"]) * cur[c]["nav"] for c in common)
                pe = sum(prev[c]["shares"] * (cur[c]["nav"] - prev[c]["nav"]) for c in common)
                rec.update({"d_aum": a1 - a0, "share_eff": se, "price_eff": pe,
                            "n": len(common)})
            else:
                rec.update({"d_aum": None, "share_eff": None, "price_eff": None, "n": 0})
        else:
            rec.update({"d_aum": None, "share_eff": None, "price_eff": None, "n": 0})
        out.append(rec)
        prev = cur
    return out


# ---------------------------------------------------------------- 底仓
def compute_anchors(universe, series, holders, splits=None, asof=None):
    """asof=None 表示"用全部已知披露"（事后视角）；给定日期则只使用该日之前已入库的记录。

    顺序很关键：先按 available_at 过滤，再从剩余记录里挑最新报告期。
    反过来（先挑最新期再判可见）会导致新一期未披露时不回退到旧一期。
    """
    splits = splits or {}
    if not holders:
        return [], []
    if asof is None:
        asof = max((s[-1]["date"] for s in series.values() if s), default="9999-12-31")
    # 失败关闭：缺 available_at 的记录一律不参与回放，也不作为兜底
    pool = [h for h in holders if h["available_at"] and h["available_at"] <= asof]
    unverified_codes = {h["etf"] for h in holders if not h["available_at"]}
    periods = sorted({h["period"] for h in pool}) or ["0000-00-00"]
    latest_p = periods[-1]
    by_etf = {}
    for h in pool:
        by_etf.setdefault(h["etf"], []).append(h)

    anchors, strips = [], []
    for code, hs in by_etf.items():
        p = max(h["period"] for h in hs)
        cur = [h for h in hs if h["period"] == p]
        feeder = sum(h["shares"] for h in cur if h["kind"] == "联接基金")
        anon = [h for h in cur if h["kind"] == "匿名机构" and h["ratio"] >= 20]

        stripped = None
        if feeder > 0 and anon:
            best = min(anon, key=lambda h: abs(h["shares"] - feeder))
            eps = abs(best["shares"] - feeder) / feeder * 100
            if eps < FEEDER_EPS:
                stripped = best
                anon = [h for h in anon if h is not best]
                strips.append({"etf": code, "period": p, "holder": best["holder"],
                               "raw": best["shares"], "feeder": feeder, "eps": eps})

        # 只有通过身份核验的实名主体才算实名底仓；匿名大户一律降为疑似
        hard = sum(h["shares"] for h in cur
                   if h["kind"] in ("汇金", "汇金资管", "证金") and h["identity"] == "verified")
        unver = sum(h["shares"] for h in cur
                    if h["kind"] in ("汇金", "汇金资管", "证金") and h["identity"] != "verified")
        sus = sum(h["shares"] for h in anon) + unver
        pend = max(h["period_end"] for h in cur)

        # 折算复权门禁：仅当拆分日晚于底仓报告期才放大，防止换季重跑二次放大
        fac, applied = 1.0, []
        pd_ = dparse(pend)
        for (sd, sr) in splits.get(code, []):
            if dparse(sd) > pd_:
                fac *= sr
                applied.append((sd, sr))
        hard *= fac
        sus *= fac

        stale = (qidx(latest_p) - qidx(p)) > 1

        anchor, status = 0.0, ""
        if hard > 0:
            anchor, status = hard, "有效 · 实名底仓"
        elif sus > 0:
            anchor, status = sus, "疑似底仓"
        else:
            status = "无底仓 · 已被联接基金剥离" if stripped else "无底仓"
        if stale and anchor > 0:
            status = "底仓过期 · 停用"
            anchor = 0.0
        if stale and anchor == 0.0 and not stripped:
            status = "底仓过期 · 停用"

        # 披露/入库时间：实时回放只能在 available_at 之后使用该底仓
        pub = max((h["published_at"] for h in cur if h["published_at"]), default="")
        avail = max((h["available_at"] for h in cur if h["available_at"]), default="")

        # 只用到 asof 为止的份额（回放时不能用未来数据）
        ser = [x for x in series.get(code, []) if x["date"] <= asof]

        # 最大缺口只用底仓报告期之后的份额，避免拿后验持仓去比先验历史
        post = [x for x in ser if x["date"] > pend]
        post_rt = [x for x in post if avail and x["date"] >= avail]
        sh_all = [x["shares"] for x in ser] or [0.0]
        # 锚定失效硬判据：总份额跌破年报/季报锚定份额 → 国家队必然已赎回，
        # 继续用旧锚点算缺口会造出不存在的"倒挂"。与 aohan 力度面板的锚定截断同口径。
        # 只用 asof 之前的份额，前缀稳定。
        if anchor > 0 and sh_all[-1] < anchor:
            status = "底仓失效 · 份额已跌破锚定"
            anchor = 0.0
        if anchor > 0 and post:
            low = min(x["shares"] for x in post)
            max_gap = anchor - low
            post_from = post[0]["date"]
        else:
            low, max_gap, post_from = None, None, None
        if anchor > 0 and post_rt:
            low_rt = min(x["shares"] for x in post_rt)
            max_gap_rt = anchor - low_rt
        else:
            low_rt, max_gap_rt = None, None
        gap = (anchor - sh_all[-1]) if anchor else None
        anchors.append({"code": code, "name": universe.get(code, {}).get("name", code),
                        "period": p, "period_end": pend, "feeder": feeder,
                        "published_at": pub, "available_at": avail,
                        "hard": hard, "sus": sus, "anchor": anchor, "status": status,
                        "cur": sh_all[-1], "low": low, "gap": gap, "adj": fac,
                        "applied": applied, "post_from": post_from,
                        "max_gap": max_gap, "low_rt": low_rt, "max_gap_rt": max_gap_rt,
                        "visible": bool(avail) and avail <= asof})

    # 有披露记录、但 asof 之前一条都不可用 -> 明确标出原因，而不是静默消失
    seen = {a["code"] for a in anchors}
    for code in {h["etf"] for h in holders} - seen:
        ser = [x for x in series.get(code, []) if x["date"] <= asof]
        why = ("底仓时间未核验 · 不可回放" if code in unverified_codes
               else "底仓未披露（截至当日）")
        anchors.append({"code": code, "name": universe.get(code, {}).get("name", code),
                        "period": "", "period_end": "", "feeder": 0.0,
                        "published_at": "", "available_at": "",
                        "hard": 0.0, "sus": 0.0, "anchor": 0.0,
                        "status": why, "cur": (ser[-1]["shares"] if ser else 0.0),
                        "low": None, "gap": None, "adj": 1.0, "applied": [],
                        "post_from": None, "max_gap": None, "low_rt": None,
                        "max_gap_rt": None, "visible": False})
    anchors.sort(key=lambda a: -(a["max_gap"] if a["max_gap"] is not None else -1e9))
    return anchors, strips


# ---------------------------------------------------------------- 个股
def compute_stocks(rows, reports=None, asof=None):
    """asof 给定时按 available_at 过滤（失败关闭：缺可用时间的一律不算）。

    period 只表示持仓所属期末；能不能用于回放看 available_at。
    reports 提供"股票×报告期"的披露表，用来区分「本期未披露」与「退出前十」。
    """
    if not rows:
        return None
    unverified = sum(1 for r in rows if not r["available_at"])
    if asof is not None:
        rows = [r for r in rows if r["available_at"] and r["available_at"] <= asof]
        if not rows:
            return None

    periods = sorted({r["period"] for r in rows})
    if not periods:
        return None

    # 期次以披露表为准：持仓表是稀疏观测，退出前十的公司本期根本没有持仓行
    elig = {}
    if reports:
        for code, per in reports.items():
            elig[code] = sorted(p for p, a in per.items()
                                if a and (asof is None or a <= asof))
    latest_of, prev_of, periods_of, no_report = {}, {}, {}, set()
    for code in {r["code"] for r in rows}:
        ps = elig.get(code)
        if not ps:
            no_report.add(code)          # 无披露表 -> 失败关闭，不做名单判定
            continue
        periods_of[code] = ps
        latest_of[code] = ps[-1]
        prev_of[code] = ps[-2] if len(ps) >= 2 else None
    all_p = sorted({p for ps in periods_of.values() for p in ps}) or periods
    latest = all_p[-1]

    # 有更新报告但尚未入库的标的：标"本期未披露"，不是"退出"
    lagging = {}
    if reports:
        for code, ps in periods_of.items():
            newer = [p for p in reports[code] if p > latest_of[code]]
            if newer:
                lagging[code] = min(newer)

    agg, pos = {}, {}
    for r in rows:
        b = BUCKET[r["htype"]]
        a = agg.setdefault(b, {}).setdefault(r["period"], {"mv": 0.0, "shares": 0.0, "codes": set()})
        a["mv"] += r["shares"] * r["price"]
        a["shares"] += r["shares"]
        a["codes"].add(r["code"])
        # 键含股东名称：同一只股票被多个社保组合持有时不再相互覆盖
        pos.setdefault((b, r["holder"], r["code"]), {})[r["period"]] = r

    chg = []
    for (b, holder, code), d in pos.items():
        if code in no_report:
            base = max((v for v in d.values()), key=lambda x: x["period"])
            chg.append({"bucket": b, "code": code, "name": base["name"], "holder": holder,
                        "tier": TIER_BUCKET.get(base["htype"], 3), "period": base["period"],
                        "lag": False, "lag_period": None, "kind": "未核验",
                        "shares": base["shares"], "delta": None, "ratio": base["ratio"],
                        "dr": None, "mv": base["shares"] * base["price"]})
            continue
        cp, pp = latest_of[code], prev_of[code]
        cur, pre = d.get(cp), (d.get(pp) if pp else None)
        base = cur or pre
        if base is None:
            continue
        rec = {"bucket": b, "code": code, "name": base["name"], "holder": holder,
               "tier": TIER_BUCKET.get(base["htype"], 3), "period": cp,
               "lag": code in lagging, "lag_period": lagging.get(code)}
        if cur is not None and pre is not None:
            rec.update(kind="调仓", shares=cur["shares"], delta=cur["shares"] - pre["shares"],
                       ratio=cur["ratio"], dr=cur["ratio"] - pre["ratio"],
                       mv=cur["shares"] * cur["price"])
        elif cur is not None:
            # 新进前十：只能证明"此前不在名单内"，不能证明从零建仓
            rec.update(kind="新进名单", shares=cur["shares"], delta=None,
                       ratio=cur["ratio"], dr=None, mv=cur["shares"] * cur["price"])
        else:
            # 退出前十：不能证明清仓（只在该公司本期报告已披露时才成立）
            rec.update(kind="退出名单", shares=None, delta=None,
                       ratio=None, dr=None, mv=0.0)
        chg.append(rec)

    up = sorted([c for c in chg if c["delta"] is not None and c["delta"] > 0.0005],
                key=lambda c: -c["delta"])[:8]
    down = sorted([c for c in chg if c["delta"] is not None and c["delta"] < -0.0005],
                  key=lambda c: c["delta"])[:8]
    return {"periods": all_p, "latest": latest,
            "prev": max((v for v in prev_of.values() if v), default=None),
            "agg": agg, "chg": chg, "up": up, "down": down,
            "asof": asof, "unverified": unverified, "lagging": lagging,
            "latest_of": latest_of, "prev_of": prev_of, "periods_of": periods_of,
            "no_report": no_report,
            "latest_avail": max((r["available_at"] for r in rows if r["available_at"]), default=""),
            "newin": [c for c in chg if c["kind"] == "新进名单"],
            "out": [c for c in chg if c["kind"] == "退出名单"], "rows": rows}


def compute_position(series, universe, win=750, big_flow=50.0,
                     acc_win=20, acc_min=100.0, max_age=250):
    """份额位置与估算底仓（替代已断供的实名倒挂）。

    没有实名持仓时，用三个可算的东西逼近"大资金在不在"：
      分位   当前份额在近 3 年（750 交易日）的分位
      回撤   距区间内份额高点的距离
      估算底仓  最后一次大额建仓日（净申购 ≥ big_flow 亿）之后 20 日的份额高点
    """
    out = []
    for code, ser in series.items():
        if universe.get(code, {}).get("tier") != 1 or len(ser) < 60:
            continue
        cur = ser[-1]["shares"]
        w = ser[max(0, len(ser) - win):]
        sh = sorted(x["shares"] for x in w)
        rank = 100.0 * sum(1 for x in sh if x <= cur) / len(sh)
        peak_row = max(w, key=lambda x: x["shares"])
        peak, peak_d = peak_row["shares"], peak_row["date"]
        dd = (cur / peak - 1) * 100 if peak else 0.0

        big = [(i, x) for i, x in enumerate(ser) if x["flow"] >= big_flow]
        est, est_d, cum = None, None, 0.0
        kind = None
        if big:
            i0, row0 = big[-1]
            seg = ser[i0:i0 + 21]
            est_row = max(seg, key=lambda x: x["shares"])
            est, est_d, kind = est_row["shares"], est_row["date"], "pulse"
            cum = sum(x["flow"] for _, x in big)
        else:
            # 没有单日脉冲，不代表没人建仓：退回到"20 日累计"口径，
            # 避免次新基金（如 A500）被误读成"从未建仓"。
            fl = [x["flow"] for x in ser]
            for i in range(len(fl) - acc_win, -1, -1):
                if sum(fl[i:i + acc_win]) >= acc_min:
                    seg = ser[i + acc_win:i + acc_win + 21]
                    if not seg:
                        continue      # 窗口贴到数据末尾，没有后续交易日，往前找
                    est_row = max(seg, key=lambda x: x["shares"])
                    est, est_d, kind = est_row["shares"], est_row["date"], "accum"
                    break
        # 累计口径：主口径是脉冲时也另算一遍，供锚点过旧时在悬浮里对照（不切换主口径）
        alt_est, alt_d = est, est_d
        if kind == "pulse":
            fl2 = [x["flow"] for x in ser]
            for k in range(len(fl2) - acc_win, -1, -1):
                if sum(fl2[k:k + acc_win]) >= acc_min:
                    seg2 = ser[k + acc_win:k + acc_win + 21]
                    if not seg2:
                        continue
                    r2 = max(seg2, key=lambda x: x["shares"])
                    alt_est, alt_d = r2["shares"], r2["date"]
                    break
        gap_est = (est - cur) if est else None
        est_age = None
        if est_d:
            est_age = next((len(ser) - 1 - k for k, x in enumerate(ser) if x["date"] == est_d), None)

        if rank <= 10 and dd <= -20:
            status, cls_ = "疑似大额撤退", "t-critical"
        elif rank <= 25:
            status, cls_ = "份额低位", "t-warn"
        elif rank >= 80:
            status, cls_ = "份额高位", "t-ok"
        else:
            status, cls_ = "中性", "t-no"

        out.append({"code": code, "name": universe[code]["name"], "cur": cur,
                    "rank": rank, "peak": peak, "peak_date": peak_d, "dd": dd,
                    "est": est, "est_date": est_d, "gap_est": gap_est, "est_kind": kind,
                    "est_age": est_age, "est_stale": bool(est_age is not None and est_age > max_age),
                    "alt_est": alt_est, "alt_date": alt_d,
                    "alt_gap": (alt_est - cur) if alt_est else None,
                    "max_flow": max(x["flow"] for x in ser),
                    "cum_all": sum(x["flow"] for x in ser),
                    "big_n": len(big), "big_cum": cum, "status": status, "cls": cls_,
                    "win_from": w[0]["date"]})
    out.sort(key=lambda x: x["rank"])
    return out


def stock_streaks(stk):
    if not stk:
        return []
    periods = stk["periods"]
    pos = {}
    for r in stk["rows"]:
        pos.setdefault((BUCKET[r["htype"]], r["holder"], r["code"]), {})[r["period"]] = r
    out = []
    for (b, holder, code), d in pos.items():
        # 连续加仓按该公司自己的报告期序列数，不用全市场期次
        ps = stk.get("periods_of", {}).get(code) or periods
        seq = [d.get(p) for p in ps]
        n = 0
        for i in range(len(seq) - 1, 0, -1):
            a, c = seq[i - 1], seq[i]
            if a and c and c["shares"] > a["shares"] + 1e-9:
                n += 1
            else:
                break
        if n <= 0:
            continue
        i0 = len(ps) - 1 - n
        first, last = seq[i0], seq[-1]
        if first is None or last is None:
            continue
        out.append({"code": code, "name": last["name"], "bucket": b,
                    "tier": TIER_BUCKET.get(last["htype"], 3),
                    "n": n, "dsh": last["shares"] - first["shares"],
                    "dr": last["ratio"] - first["ratio"], "shares": last["shares"],
                    "from": ps[i0], "to": ps[-1]})
    out.sort(key=lambda x: (-x["n"], -x["dsh"]))
    return out


def streak_stats(series):
    out = {}
    for code, ser in series.items():
        flows = [r["flow"] for r in ser]
        dates = [r["date"] for r in ser]
        cur = 0
        for f in reversed(flows):
            if f > 0:
                cur += 1
            else:
                break
        best, run, end = 0, 0, -1
        for i, f in enumerate(flows):
            if f > 0:
                run += 1
                if run > best:
                    best, end = run, i
            else:
                run = 0
        weeks, order, week_rows = {}, [], {}
        for i, (d, f) in enumerate(zip(dates, flows)):
            k = week_key(d)
            if k not in weeks:
                weeks[k] = 0.0
                order.append(k)
                week_rows[k] = []
            weeks[k] += f
            week_rows[k].append(i)
        wv = [weeks[k] for k in order]
        wcur = 0
        for v in reversed(wv):
            if v > 0:
                wcur += 1
            else:
                break
        wbest, wrun, wend = 0, 0, -1
        for i, v in enumerate(wv):
            if v > 0:
                wrun += 1
                if wrun > wbest:
                    wbest, wend = wrun, i
            else:
                wrun = 0
        s0 = max(0, end - best + 1)
        # 周连胜的起止日期、期间指数与周均：与日表同口径（用各标的自身基准的 px 复利，不是净值）
        w_dfrom = w_dto = w_idx = w_avg = None
        if wend >= 0 and wbest:
            w0 = max(0, wend - wbest + 1)
            idxs = [i for k in order[w0:wend + 1] for i in week_rows[k]]
            if idxs:
                i0, i1 = min(idxs), max(idxs)
                w_dfrom, w_dto = dates[i0], dates[i1]
                lvl = 1.0
                for j in range(i0, i1 + 1):
                    lvl *= (1 + ser[j]["px"] / 100.0)
                w_idx = (lvl - 1.0) * 100.0
                w_avg = sum(flows[i0:i1 + 1]) / wbest
        out[code] = {"d_cur": cur, "d_best": best,
                     "d_from": dates[s0] if end >= 0 else None,
                     "d_to": dates[end] if end >= 0 else None,
                     "d_amt": sum(flows[s0:end + 1]) if end >= 0 else 0.0,
                     "d_avg": (sum(flows[s0:end + 1]) / best) if best else 0.0,
                     "d_idx": (lambda c: (c - 1) * 100)(__import__("functools").reduce(lambda a, r: a * (1 + r["px"] / 100), ser[s0:end + 1], 1.0)) if end >= 0 else 0.0,
                     "d_nav": ((ser[end]["nav"] / ser[s0]["nav"] - 1) * 100) if end > s0 else 0.0,
                     "w_cur": wcur, "w_best": wbest,
                     "w_from": order[max(0, wend - wbest + 1)] if wend >= 0 else None,
                     "w_to": order[wend] if wend >= 0 else None,
                     "w_dfrom": w_dfrom, "w_dto": w_dto,
                     "w_idx": w_idx, "w_avg": w_avg,
                     "w_latest": flows[-1],
                     "w_amt": sum(wv[max(0, wend - wbest + 1):wend + 1]) if wend >= 0 else 0.0}
    return out


# ---------------------------------------------------------------- 图
def chart_combo(mkt, w=1150, h=352):
    """份额（左轴）+ 沪深300（右轴）。两个量纲不同，各给一根轴，
    比形状而不比数值；绝对规模放进悬浮提示。"""
    mkt = mkt[-CHART_N:]
    L, R, T, B = 68, 64, 44, 34
    pw, ph = w - L - R, h - T - B
    n = len(mkt)
    xs = [L + (pw * i / (n - 1) if n > 1 else pw / 2) for i in range(n)]
    sh = [m["shares1"] for m in mkt]
    ix = [m["index"] for m in mkt]
    lo1, hi1 = min(sh), max(sh)
    p1 = (hi1 - lo1) * 0.06 or 1.0
    lo1, hi1 = lo1 - p1, hi1 + p1
    t1 = nice_ticks(lo1, hi1, 5)
    lo2, hi2 = min(ix), max(ix)
    p2 = (hi2 - lo2) * 0.06 or 1.0
    lo2, hi2 = lo2 - p2, hi2 + p2
    t2 = nice_ticks(lo2, hi2, 5)
    y1 = lambda v: T + ph * (1 - (v - lo1) / (hi1 - lo1 or 1))
    y2 = lambda v: T + ph * (1 - (v - lo2) / (hi2 - lo2 or 1))

    _ser = json.dumps([[d6(m["date"]), round(m["shares1"], 1), round(m.get("aum") or 0),
                        round(m["flow1"], 1), (None if m["z1"] is None else round(m["z1"], 1)),
                        round(m["index"], 0)]
                       for m in mkt], ensure_ascii=False, separators=(",", ":"))
    p = [f'<svg class="chart" data-l="{L}" data-pw="{pw}" data-n="{n}" data-series=\'{_ser}\' '
         f'viewBox="0 0 {w} {h}" width="100%" preserveAspectRatio="xMidYMid meet" role="img" '
         f'aria-label="第一层合计份额与沪深300对照">'
         '<title>第一层合计份额与沪深300对照（左轴份额 / 右轴指数）</title>']
    p.append('<defs><linearGradient id="gsh" x1="0" y1="0" x2="0" y2="1">'
             '<stop offset="0%" stop-color="#2f6fde" stop-opacity="0.28"/>'
             '<stop offset="100%" stop-color="#2f6fde" stop-opacity="0.02"/></linearGradient></defs>')
    for v in t1:
        yy = y1(v)
        p.append(f'<line x1="{L}" y1="{yy:.1f}" x2="{w-R}" y2="{yy:.1f}" stroke="#eceff4"/>')
        p.append(f'<text x="{L-8}" y="{yy+4:.1f}" font-size="10.5" fill="#8b93a1" text-anchor="end">{v:,.0f}</text>')
    for v in t2:
        yy = y2(v)
        p.append(f'<text x="{w-R+8}" y="{yy+4:.1f}" font-size="10.5" fill="#c98a2e" text-anchor="start">{v:,.0f}</text>')

    area = [f'M {xs[0]:.1f} {T+ph:.1f}'] + \
           [f'L {xs[i]:.1f} {y1(m["shares1"]):.1f}' for i, m in enumerate(mkt)] + \
           [f'L {xs[-1]:.1f} {T+ph:.1f} Z']
    p.append(f'<path d="{" ".join(area)}" fill="url(#gsh)"/>')
    p.append(seg_path(xs, [y1(m["shares1"]) for m in mkt], "#2f6fde", 1.9))
    p.append(seg_path(xs, [y2(m["index"]) for m in mkt], "#d9861a", 2.4))
    p.append(f'<circle cx="{xs[-1]:.1f}" cy="{y2(mkt[-1]["index"]):.1f}" r="3.2" fill="#d9861a"/>')
    p.append(f'<circle cx="{xs[-1]:.1f}" cy="{y1(mkt[-1]["shares1"]):.1f}" r="3.2" fill="#2f6fde"/>')

    months, seen = [], set()
    for i, m in enumerate(mkt):
        if m["date"][:7] not in seen:
            seen.add(m["date"][:7])
            months.append(i)
    step = max(1, round(len(months) / 10))
    for k, i in enumerate(months):
        if k % step:
            continue
        d = mkt[i]["date"]
        p.append(f'<text x="{xs[i]:.1f}" y="{h-10}" font-size="10.5" fill="#8b93a1" '
                 f'text-anchor="middle">{d[2:4]}/{d[5:7]}</text>')
    # 不逐日铺透明 rect（每天只有 2px 宽，鼠标根本停不准），
    # 改成整图监听 + 前端按坐标找最近一天
    p.append(f'<rect class="hot" x="{L}" y="{T}" width="{pw}" height="{ph}" fill="transparent"/>')
    p.append(f'<g font-size="11" fill="#5b6472">'
             f'<line x1="{L}" y1="18" x2="{L+22}" y2="18" stroke="#2f6fde" stroke-width="2.2"/>'
             f'<text x="{L+28}" y="22">第一层合计份额（亿份 · 左轴）</text>'
             f'<line x1="{L+250}" y1="18" x2="{L+272}" y2="18" stroke="#d9861a" stroke-width="2.4"/>'
             f'<text x="{L+278}" y="22">沪深300 还原（点 · 右轴，悬浮看约值）</text></g>')
    p.append("</svg>")
    return "".join(p)


def chart_flow_z(mkt, w=1150, h=380):
    mkt = mkt[-CHART_N:]
    L, R, T, B = 68, 56, 26, 30
    pw, ph = w - L - R, h - T - B
    n = len(mkt)
    vals = [m["flow1"] for m in mkt]
    lo = min(vals + [0.0])
    hi = max(vals + [0.0]) * 1.06
    t = nice_ticks(lo, hi, 4)
    y = lambda v: T + ph * (1 - (v - lo) / (hi - lo or 1))
    y0 = y(0.0)
    slot = pw / max(1, n)
    bw = max(1.6, slot * 0.6)
    # Z 轴对称 ±Z_PLOT_RANGE，超出部分截断绘制（否则 ±20 的极值会把线甩出画布）
    Z_RANGE = Z_PLOT_RANGE
    yz = lambda z: T + ph * (1 - (max(-Z_RANGE, min(Z_RANGE, z)) + Z_RANGE) / (2 * Z_RANGE))

    _ser2 = json.dumps([[d6(m["date"]), round(m["flow1"], 1),
                         (None if m["z1"] is None else round(m["z1"], 1))]
                        for m in mkt], ensure_ascii=False, separators=(",", ":"))
    p = [f'<svg class="chart" data-l="{L}" data-pw="{pw}" data-n="{n}" data-series=\'{_ser2}\' '
         f'viewBox="0 0 {w} {h}" width="100%" preserveAspectRatio="xMidYMid meet" role="img" '
         f'aria-label="第一层每日净申购与滚动60日Z"><title>第一层每日净申购与滚动60日Z-Score</title>']
    for v in t:
        yy = y(v)
        p.append(f'<line x1="{L}" y1="{yy:.1f}" x2="{w-R}" y2="{yy:.1f}" stroke="#eceff4"/>')
        p.append(f'<text x="{L-8}" y="{yy+4:.1f}" font-size="11" fill="#8b93a1" text-anchor="end">{v:,.0f}</text>')
    yy = yz(0.0)
    p.append(f'<line x1="{L}" y1="{yy:.1f}" x2="{w-R}" y2="{yy:.1f}" stroke="#dfe3ea"/>')
    for z, lab in ((Z_L1, "2.5"), (Z_L3, "5.0")):
        yy = yz(z)
        p.append(f'<line x1="{L}" y1="{yy:.1f}" x2="{w-R}" y2="{yy:.1f}" stroke="#e8a33d" '
                 f'stroke-width="1" stroke-dasharray="4 4" opacity="0.65"/>')
        p.append(f'<text x="{w-R+4}" y="{yy+4:.1f}" font-size="10.5" fill="#c98a2e">Z {lab}</text>')
    for z, lab in ((Z_RANGE, f"+{Z_RANGE:.0f}"), (0.0, "0"), (-Z_RANGE, f"-{Z_RANGE:.0f}")):
        p.append(f'<text x="{w-R+4}" y="{yz(z)+4:.1f}" font-size="10" fill="#b8bec9">{lab}</text>')
    bars = {"#d64545": [], "#17935f": []}
    for i, m in enumerate(mkt):
        cx = L + slot * (i + 0.5)
        v = m["flow1"]
        yy = y(v)
        top, hgt = min(yy, y0), max(1.0, abs(yy - y0))
        color = "#d64545" if v > 0 else "#17935f"
        bars[color].append(f"M{cx-bw/2:.1f} {top:.1f}h{bw:.1f}v{hgt:.1f}h-{bw:.1f}z")
    for color, cmds in bars.items():
        if cmds:
            p.append(f'<path d="{"".join(cmds)}" fill="{color}" opacity="0.8"/>')
    zpts = [(L + slot * (i + 0.5), yz(m["z1"])) for i, m in enumerate(mkt) if m["z1"] is not None]
    if len(zpts) > 1:
        p.append(seg_path([q[0] for q in zpts], [q[1] for q in zpts], "#6a3fb5", 1.8, 0.9))
    for i, m in enumerate(mkt):
        if m["z1"] is not None and m["z1"] >= Z_L1:
            p.append(f'<circle cx="{L+slot*(i+0.5):.1f}" cy="{yz(m["z1"]):.1f}" r="2.8" fill="#6a3fb5"/>')
    # 流出侧同样标极值：Z ≤ −2 是弱退出的判定条件之一，不该只在线上体现
    for i, m in enumerate(mkt):
        if m["z1"] is not None and m["z1"] <= EXIT_Z:
            p.append(f'<circle cx="{L+slot*(i+0.5):.1f}" cy="{yz(m["z1"]):.1f}" r="2.6" '
                     f'fill="#17935f" opacity="0.9"/>')
    p.append(f'<line x1="{L}" y1="{y0:.1f}" x2="{w-R}" y2="{y0:.1f}" stroke="#c7ccd6"/>')
    months, seen = [], set()
    for i, m in enumerate(mkt):
        if m["date"][:7] not in seen:
            seen.add(m["date"][:7])
            months.append(i)
    step = max(1, round(len(months) / 10))
    for k, i in enumerate(months):
        if k % step:
            continue
        d = mkt[i]["date"]
        p.append(f'<text x="{L+slot*(i+0.5):.1f}" y="{h-8}" font-size="10.5" fill="#8b93a1" '
                 f'text-anchor="middle">{d[2:4]}/{d[5:7]}</text>')
    p.append(f'<g font-size="11" fill="#5b6472">'
             f'<rect x="{L}" y="8" width="10" height="8" fill="#d64545" opacity="0.8"/>'
             f'<text x="{L+14}" y="16">第一层每日净申购（亿元 · 左轴）</text>'
             f'<line x1="{L+250}" y1="12" x2="{L+272}" y2="12" stroke="#6a3fb5" stroke-width="1.8"/>'
             f'<text x="{L+278}" y="16">滚动 60 日 Z-Score（右轴）</text></g>')
    p.append("</svg>")
    return "".join(p)


def chart_mini(periods, values, color, w=360, h=170):
    L, R, T, B = 48, 16, 14, 24
    pw, ph = w - L - R, h - T - B
    n = len(periods)
    xs = [L + (pw * i / (n - 1) if n > 1 else pw / 2) for i in range(n)]
    lo, hi = min(values), max(values)
    pad = (hi - lo) * 0.22 or (abs(hi) * 0.05 or 1.0)
    lo, hi = lo - pad, hi + pad
    y = lambda v: T + ph * (1 - (v - lo) / (hi - lo))
    p = [f'<svg viewBox="0 0 {w} {h}" width="100%" preserveAspectRatio="xMidYMid meet" role="img">']
    for v in nice_ticks(lo, hi, 3):
        yy = y(v)
        p.append(f'<line x1="{L}" y1="{yy:.1f}" x2="{w-R}" y2="{yy:.1f}" stroke="#eff1f5"/>')
        p.append(f'<text x="{L-6}" y="{yy+3.5:.1f}" font-size="9.5" fill="#9aa1ad" text-anchor="end">{v:,.0f}</text>')
    poly = " ".join(f'{xs[i]:.1f},{y(v):.1f}' for i, v in enumerate(values))
    p.append(f'<polygon points="{xs[0]:.1f},{T+ph:.1f} {poly} {xs[-1]:.1f},{T+ph:.1f}" fill="{color}" opacity="0.10"/>')
    p.append(seg_path(xs, [y(v) for v in values], color, 2.1))
    for i, v in enumerate(values):
        p.append(f'<circle cx="{xs[i]:.1f}" cy="{y(v):.1f}" r="2.6" fill="#fff" stroke="{color}" stroke-width="1.6">'
                 f'<title>{qlabel(periods[i])}｜{v:,.0f} 亿</title></circle>')
        p.append(f'<text x="{xs[i]:.1f}" y="{h-8}" font-size="9.5" fill="#9aa1ad" text-anchor="middle">{qlabel(periods[i])}</text>')
    p.append("</svg>")
    return "".join(p)


def heat_color(v, cap):
    if abs(v) < 1e-9:
        return "#fafbfc", "#aab1bd"
    k = clamp(abs(v) / (cap or 1))
    if v > 0:
        return f"rgba(214,69,69,{0.10 + 0.72*k:.2f})", "#7a1d1d" if k > 0.55 else "#442222"
    return f"rgba(23,147,95,{0.10 + 0.72*k:.2f})", "#0f4a30" if k > 0.55 else "#173a2c"


# ---------------------------------------------------------------- CSS
CSS = """
*{box-sizing:border-box}
body{margin:0;background:#f4f6f9;color:#17202a;
 font-family:"Microsoft YaHei","PingFang SC","Hiragino Sans GB","Segoe UI",Roboto,sans-serif;
 -webkit-font-smoothing:antialiased}
.wrap{max-width:1220px;margin:0 auto;padding:26px 22px 60px}
header{display:flex;align-items:flex-end;justify-content:space-between;gap:18px;flex-wrap:wrap;margin-bottom:14px}
h1{font-size:25px;margin:0 0 6px;letter-spacing:.3px}
.sub{color:#6b7280;font-size:13px;line-height:1.6}
.pill{display:inline-block;padding:3px 9px;border-radius:999px;background:#eef2f9;color:#3d5a80;
 font-size:11.5px;letter-spacing:.2px;margin-left:8px;vertical-align:2px}
.banner{background:#fff8e8;border:1px solid #f3e0b6;border-left:4px solid #e8a33d;border-radius:8px;
 padding:11px 14px;font-size:12.5px;color:#7a5b1c;line-height:1.7;margin-bottom:18px}
.kpis{display:grid;grid-template-columns:repeat(5,1fr);gap:12px;margin-bottom:16px}
.kpi{background:#fff;border:1px solid #e6e9ef;border-radius:11px;padding:13px 15px}
.kpi .lab{font-size:11.5px;color:#7b8391;margin-bottom:7px;letter-spacing:.2px}
.kpi .val{font-size:23px;font-weight:600;letter-spacing:-.4px;line-height:1.15}
.kpi .val small{font-size:12px;font-weight:400;color:#8b93a1;margin-left:3px}
.kpi .note{font-size:11.5px;color:#8b93a1;margin-top:5px;line-height:1.5}
.card{background:#fff;border:1px solid #e6e9ef;border-radius:12px;padding:16px 18px 14px;margin-bottom:16px}
.card h2{font-size:14.5px;margin:0 0 2px;display:flex;align-items:center;gap:8px}
.card h2 .no{background:#17202a;color:#fff;font-size:11px;width:18px;height:18px;border-radius:5px;
 display:inline-flex;align-items:center;justify-content:center;font-weight:600}
.card .desc{color:#7b8391;font-size:12px;margin:4px 0 12px;line-height:1.65}
.scroll{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:12.5px;white-space:nowrap}
th{font-size:11.5px;color:#7b8391;font-weight:500;text-align:right;padding:7px 9px;border-bottom:1px solid #e6e9ef;background:#fbfcfd}
th:first-child,td:first-child{text-align:left}
th.l,td.l{text-align:left}
td{padding:7px 9px;border-bottom:1px solid #f0f2f6;text-align:right;font-variant-numeric:tabular-nums}
tbody tr:hover{background:#fafbfe}
.up{color:#d64545}
.down{color:#17935f}
.muted{color:#9aa1ad}
.tag{display:inline-block;padding:1.5px 7px;border-radius:5px;font-size:11px;margin-right:4px;line-height:1.6}
.t-critical{background:#fdecec;color:#bf3b2e}
.t-extreme{background:#7a1d1d;color:#fff}
.t-warn{background:#fff2e6;color:#c2621a}
.t-l2{background:#eef2fb;color:#3f5fa8}
.t-exit{background:#e8f5ee;color:#146b45}
.t-observe{background:#f3f6ea;color:#6b7a2a}
.t-enter{background:#eaf2fd;color:#1e5fa8}
.t-dim{background:#f1f2f5;color:#6b7280}
.t-ok{background:#eaf7f0;color:#1c7a4e}
.t-no{background:#f6f7f9;color:#9aa1ad}
.tier1{background:#fdecec;color:#bf3b2e}
.tier2{background:#eef2fb;color:#3f5fa8}
.tier3{background:#f3f4f6;color:#6b7280}
.two{display:grid;grid-template-columns:1fr 1fr;gap:16px}
@media(max-width:900px){.kpis{grid-template-columns:repeat(2,1fr)}.two{grid-template-columns:1fr}}
.heat td{padding:5px 4px;text-align:center;font-size:11.5px;border-bottom:none}
.heat th{padding:5px 4px;text-align:center;font-size:11px}
.heat td.name{text-align:left;font-size:12px;color:#374151;white-space:nowrap;padding-left:8px}
svg{display:block;width:100%;height:auto;max-width:100%}
.chart{cursor:crosshair}
#tip{position:fixed;display:none;pointer-events:none;background:#17202a;color:#fff;
 padding:6px 9px;border-radius:6px;font-size:11.5px;line-height:1.6;z-index:99;
 box-shadow:0 4px 14px rgba(0,0,0,.18);white-space:nowrap}
.hmwrap{border:1px solid #eef1f5;border-radius:8px;overflow-x:auto}
.legend{display:flex;gap:14px;font-size:11.5px;color:#7b8391;margin-top:9px;flex-wrap:wrap}
.mini{display:grid;grid-template-columns:repeat(3,1fr);gap:13px}
.mini .p{border:1px solid #eef1f5;border-radius:9px;padding:11px 11px 4px;background:#fcfdfe}
.mini .p .t{font-size:12px;color:#5b6472;display:flex;justify-content:space-between;align-items:baseline;margin-bottom:3px}
.mini .p .t b{font-size:16px;color:#17202a;font-weight:600}
.mini .p .s{font-size:11px;color:#9aa1ad;margin:-1px 0 3px}
.seg{display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:12px}
.seg .lb{font-size:11.5px;color:#9aa1ad;margin-right:2px}
.seg .sp{width:20px}
.seg button{font:inherit;font-size:12px;padding:5px 12px;border:1px solid #e6e9ef;background:#fff;
 color:#5b6472;border-radius:7px;cursor:pointer;line-height:1.5}
.seg button:hover{border-color:#c9d2df}
.seg button.on{background:#17202a;color:#fff;border-color:#17202a}
.panel{display:block}
.cnt{font-size:12px;color:#7b8391;margin-top:11px}
.cnt b{color:#17202a;font-size:13px}
.chk{display:inline-block;width:15px;text-align:center;font-weight:600}
footer{color:#9aa1ad;font-size:11.5px;line-height:1.8;margin-top:24px;border-top:1px solid #e6e9ef;padding-top:14px}
"""


# ---------------------------------------------------------------- 渲染
def render(series, mkt, dates, streak, cut99, universe, anchors, strips, stk, splits=None,
           warnings=None, force=None, futpanel=None, diverg=None, aumattr=None):
    splits = splits or {}
    warnings = warnings or []
    force = force or []
    futpanel = futpanel or []
    diverg = diverg or []
    aumattr = aumattr or []
    last = mkt[-1]
    win = [m for m in mkt if m["date"] >= WIN_START]
    win_flow = sum(m["flow1"] for m in win)
    win_flow2 = sum(m["flow2"] for m in win)
    win_days = len(win)

    l1 = [c for c in universe if universe[c]["tier"] == 1]
    l2 = [c for c in universe if universe[c]["tier"] == 2]

    bucket = {}
    for code in list(l1) + list(l2):
        t = universe[code]["tier"]
        k = "第一层 · 宽基" if t == 1 else "第二层 · 国资主题"
        bucket.setdefault(k, 0.0)
        for r in series[code]:
            if r["date"] >= WIN_START:
                bucket[k] += r["flow"]
    bt = sum(bucket.values()) or 1.0

    inv = anchors
    n_alert = sum(1 for a in inv if (a["gap"] or 0) > 0)
    n_ever = sum(1 for a in inv if (a["max_gap_rt"] or 0) > 0)
    n_off = sum(1 for a in inv if a["status"].startswith(("无底仓", "底仓过期")))

    last_rows = [series[c][-1] for c in universe if c in series and series[c][-1]["date"] == last["date"]]
    last_rows.sort(key=lambda r: -r["score"])

    sig = [r for r in (x for c in series for x in series[c])
           if any(t not in ("成长降权", "T2吸筹") for t, _ in r["tags"])]
    sig.sort(key=lambda r: (r["date"], -r["score"]))
    KEY = ("托底·一类", "异常大额·三类", "逆势·二类", "疑似弱退出", "弱退出确认", "入场验证")
    key_all = [r for r in sig if any(t in KEY for t, _ in r["tags"])]
    # 同分时优先取更近的事件，否则并列满分会被最早那批占满
    sig_key = sorted(key_all, key=lambda r: (r["score"], r["date"]), reverse=True)[:8]
    big_up = sorted([r for r in key_all if r["px"] >= 0], key=lambda r: -r["flow"])[:8]
    _grp = {}
    for _r in key_all:
        if any(t == "托底·一类" for t, _ in _r["tags"]):
            _grp.setdefault(_r["date"], []).append(_r)
    ev_rows = sorted(_grp.items(), key=lambda kv: -sum(x["flow"] for x in kv[1]))[:8]
    sig_key.sort(key=lambda r: r["date"], reverse=True)
    sig_recent = sig[-14:][::-1]

    hd = [m["date"] for m in mkt[-12:]]
    # 各标的上市时间不同，不能用全局下标索引各自的序列
    pos = {c: {r["date"]: r for r in series[c]} for c in series}
    hcap = max([abs(pos[c][d]["flow"]) for c in l1 + l2
                for d in hd if d in pos.get(c, {})] + [1.0])

    ss = streak_stats(series)
    qs = stock_streaks(stk)

    o = []
    o.append('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">')
    o.append('<meta name="viewport" content="width=device-width,initial-scale=1">')
    o.append(f'<title>国家队资金入场与退出监控 {BUILD_VERSION}</title>')
    o.append(f"<style>{CSS}</style></head><body><div class='wrap'>")

    o.append("<header><div>"
             f"<h1>国家队资金入场与退出监控<span class='pill'>{BUILD_VERSION} · 三层口径</span></h1>"
             f"<div class='sub'>数据窗口 {mkt[0]['date']} — {last['date']}　·　{len(mkt)} 个交易日　·　"
             f"{len(universe)} 只标的（一层 {len(l1)} / 二层 {len(l2)}）　·　生成于 {dt.datetime.now():%Y-%m-%d %H:%M}</div>"
             "</div></header>")

    mode = data_mode()
    if mode == "real":
        _tail = [r for c in series for r in series[c] if r["tail_share"] > 0]
        _bs = [r for c in series for r in series[c] if r["basis"] is not None]
        _sk = [r for c in series for r in series[c] if r["skew"] is not None]
        tspan = (f"{min(r['date'] for r in _tail)} ~ {max(r['date'] for r in _tail)}"
                 if _tail else "无")
        miss_mod = [x for x, ok in (("ETF 十大持有人底仓", bool(inv)),
                                    ("个股十大流通股东", bool(stk))) if not ok]
        o.append("<div class='banner' style='background:#eef6ee;border-color:#c9dfc9;"
                 "border-left-color:#2f7d4f;color:#1f5233'><b>真实数据</b>　"
                 f"份额/净值/行情来自 Tushare，{len(series)} 只，{dates[0]} ~ {dates[-1]}。"
                 f"盘口因子覆盖：尾盘 {len(_tail)} 行（{tspan}）、基差 {len(_bs)} 行、偏度 {len(_sk)} 行；"
                 "缺失日期按规则降级，不猜。"
                 + (f"　未接入：{'、'.join(miss_mod)}，对应板块为空。" if miss_mod else "")
                 + "</div>")
    else:
        o.append("<div class='banner'><b>演示数据。</b>ETF 序列按 2026 年公开报道校准（1 月减持、Q2 约 1700 亿买入、"
                 f"9/1 以来第一层净申购 {win_flow:+,.0f} 亿、单日峰值 895.7 亿），个股为 40 余只样本的模拟序列，"
                 "<b>不是真实行情</b>。且盘口字段（溢价/基差/尾盘）与份额变动是<b>同源构造</b>的——"
                 "本页只能验证界面与计算流程，<b>不能用来校准阈值或证明识别准确率</b>。"
                 "真实数据按同样表头写入 <code>data/</code> 后重跑 <code>python build.py</code>。</div>")

    if not last.get("is_complete", True):
        miss = "、".join(last.get("missing") or []) or "未知"
        o.append(f"<div class='banner' style='background:#fdecec;border-color:#f0c2c2;"
                 f"border-left-color:#bf3b2e;color:#8a2320'><b>最新交易日数据不完整</b>　"
                 f"{last['date']} 实收 {last.get('n')}/{last.get('n_all')} 只（缺失：{esc(miss)}）。"
                 f"该日的 Z、分级、滚动分位<b>已置空</b>，合计只作展示，不进任何统计。</div>")

    # 1 KPI
    o.append("<div class='kpis'>")
    o.append(f"<div class='kpi'><div class='lab'>第一层净申购 · 窗口</div>"
             f"<div class='val {cls(win_flow)}'>{win_flow:+,.0f}<small>亿元</small></div>"
             f"<div class='note'>{win_days} 日（{win[0]['date']} 起）· 日均 {win_flow/max(1,win_days):+,.1f} 亿</div></div>")
    o.append(f"<div class='kpi'><div class='lab'>第二层净申购 · 窗口</div>"
             f"<div class='val {cls(win_flow2)}'>{win_flow2:+,.0f}<small>亿元</small></div>"
             f"<div class='note'>国资主题 3 只，仅作辅助观察</div></div>")
    # 用"百分位排名"表达，比裸 Z 值直观；Z 放在脚注里备查
    _w60 = [m["flow1"] for m in mkt[-61:-1] if m["is_complete"]]
    _pctl = (100.0 * sum(1 for v in _w60 if v <= last["flow1"]) / len(_w60)
             if _w60 and last["is_complete"] else None)
    _med = median(_w60) if _w60 else None
    o.append(f"<div class='kpi'><div class='lab'>一层申购额排名（近 60 日）</div>"
             f"<div class='val'>{'—' if _pctl is None else f'{_pctl:.0f}'}<small>百分位</small></div>"
             f"<div class='note'>Z {fmt(last['z1'],2)}　·　60 日中位 {(f'{_med:,.1f}') if _med is not None else '—'} 亿"
             f"　·　当日 {last['flow1']:+,.1f} 亿<br>"
             f"{'<b style=\"color:#bf3b2e\">三类触发</b>' if last['lvl']==3 else ('<b style=\"color:#c2621a\">一类触发</b>' if last['lvl']==1 else '未触发')}"
             f"（阈值 Z 2.5 / 5.0）</div></div>")
    o.append(f"<div class='kpi'><div class='lab'>一层连续净流入</div>"
             f"<div class='val'>{streak}<small>个交易日</small></div>"
             f"<div class='note'>单日极值分位线 {cut99:,.0f} 亿（300+50 合计）</div></div>")
    if inv:
        o.append(f"<div class='kpi'><div class='lab'>倒挂告警（当前 / 曾）</div>"
                 f"<div class='val {'up' if n_alert else ''}'>{n_alert}<small>/</small>"
                 f"<span style='color:#c98a2e'>{n_ever}</span><small>只</small></div>"
                 f"<div class='note'>另有 {n_off} 只底仓被剥离或过期</div></div>")
    else:
        o.append("<div class='kpi'><div class='lab'>倒挂告警（当前 / 曾）</div>"
                 "<div class='val '>—<small>/</small><span style='color:#c98a2e'>—</span></div>"
                 "<div class='note'>底仓数据未接入（etf_holders.csv 为空），无法判定</div></div>")
    o.append("</div>")

    _card_no = [0]
    def cn():
        _card_no[0] += 1
        return _card_no[0]

    # 1 宏观力度面板（存量/流量/结构，统一 252 日分位）
    fr = force[-1] if force else {}

    def _qcell(q):
        if q is None:
            return "—", "<span class='tag t-no'>样本不足</span>"
        # 展示向下取整，避免 84.x% 四舍五入成 85% 却仍标「中性」的读数矛盾
        s = "{}%".format(int(math.floor(q + 1e-9)))
        if q >= 85:
            return s, "<span class='tag t-critical'>强 · 近一年前15%</span>"
        if q <= 15:
            return s, "<span class='tag t-ok'>弱 · 近一年后15%</span>"
        return s, "<span class='tag t-no'>中性</span>"

    _frows = [
        ("存量", "头部4只300ETF规模 / 沪深300流通市值",
         "—" if fr.get("head_pct") is None else "{}%".format(fmt(fr["head_pct"], 3)), "head_pct"),
        ("存量", "第一层宽基规模 / 沪深300流通市值",
         "—" if fr.get("l1_pct") is None else "{}%".format(fmt(fr["l1_pct"], 3)), "l1_pct"),
        ("流量", "5日净申购 / 流通市值（bp）",
         "—" if fr.get("bp5") is None else fmt(fr["bp5"], 1), "bp5"),
        ("流量", "20日净申购 / 流通市值（bp）",
         "—" if fr.get("bp20") is None else fmt(fr["bp20"], 1), "bp20"),
        ("结构", "头部4只规模占第一层总规模（集中度）",
         "—" if fr.get("cr4") is None else "{}%".format(fmt(fr["cr4"], 1)), "cr4"),
    ]
    _qs = [fr.get(k + "_q") for _, _, _, k in _frows]
    _qs = [q for q in _qs if q is not None]
    _score = sum(_qs) / len(_qs) if _qs else None
    _red = sum(1 for q in _qs if q >= 85)
    _green = sum(1 for q in _qs if q <= 15)
    _cap = fr.get("cap")

    o.append(f"<div class='card'><h2><span class='no'>{cn()}</span>宏观力度面板 · 存量 / 流量 / 结构</h2>"
             "<div class='desc'>把资金力度拆成三维：<b>存量</b>看场上还有多少子弹（ETF 规模 / 沪深300流通市值），"
             "<b>流量</b>看现在在不在扣扳机（净申购归一化成 bp，跨年份可比），"
             "<b>结构</b>看子弹装进哪几只（头部4只集中度 CR4）。"
             "所有指标统一换算成 <b>252 日分位</b>（只用当日之前、样本≥60 日才给值）："
             "≥85% 标红＝近一年最强一档，≤15% 标绿＝最弱一档。"
             "<b>多个指标同时亮才是真力度；只有一两个亮可能是单一口径的噪声。</b>"
             "综合力度为不会失效的分位等权均值（仅概览，不代表概率）；分位展示向下取整，"
             "档位判定仍用未取整值。数据缺失留空、不猜测。</div>")
    o.append("<div class='kpis' style='grid-template-columns:repeat(4,1fr);margin-bottom:12px'>")
    o.append(f"<div class='kpi'><div class='lab'>综合力度（分位均值）</div>"
             f"<div class='val'>{'—' if _score is None else fmt(_score, 0)}<small>/100</small></div>"
             f"<div class='note'>5 项分位等权均值（有值 {len(_qs)} 项），仅作概览；非概率</div></div>")
    o.append(f"<div class='kpi'><div class='lab'>强档（≥85%）</div>"
             f"<div class='val'>{_red}<small>/{len(_frows)}</small></div>"
             f"<div class='note'>红＝近一年最强一档</div></div>")
    o.append(f"<div class='kpi'><div class='lab'>弱档（≤15%）</div>"
             f"<div class='val'>{_green}<small>/{len(_frows)}</small></div>"
             f"<div class='note'>绿＝近一年最弱一档</div></div>")
    o.append(f"<div class='kpi'><div class='lab'>分母 · 沪深300流通市值</div>"
             f"<div class='val'>{'—' if _cap is None else fmt(_cap / 10000.0, 2)}<small>万亿</small></div>"
             f"<div class='note'>{'取自 tushare index_dailybasic.float_mv（流通市值口径）' if _cap is not None else '未取到流通市值，本卡留空'}</div></div>")
    o.append("</div>")
    o.append("<div class='scroll'><table><thead><tr><th class='l'>维度</th><th class='l'>指标</th>"
             "<th>最新值</th><th>252日分位</th><th class='l'>档位</th></tr></thead><tbody>")
    for _dim, _name, _val, _key in _frows:
        _qs_txt, _tag = _qcell(fr.get(_key + "_q"))
        o.append(f"<tr><td class='l muted'>{_dim}</td><td class='l'>{_name}</td>"
                 f"<td>{_val}</td><td>{_qs_txt}</td><td class='l'>{_tag}</td></tr>")
    o.append("</tbody></table></div>")
    o.append("<div class='legend'><span>分位展示向下取整；档位判定用未取整值（强档 ≥85%、弱档 ≤15%）；"
             "综合力度为 5 项分位等权均值，仅作概览</span>"
             "<span>bp＝占流通市值万分之一；归一化后才能跨年份比较</span>"
             "<span>ETF 规模 ≠ 国家队持仓：定投、保险、做市、产品切换都会推高规模</span>"
             "<span>分位只吸收中枢台阶，不提供绝对刻度；不同年份的同一百分比不可直接比较</span></div></div>")

    # 4 份额与指数
    _l1_series = [c for c in l1 if c in series]
    _l1_present = sum(1 for c in _l1_series if series[c][-1]["date"] == last["date"])
    _l1_ok = last.get("is_complete") and _l1_present == len(l1)
    comp = ("完整" if _l1_ok else
            f"部分缺失（第一层 {_l1_present}/{len(l1)}；监控池 {last.get('n')}/{last.get('n_all')}）")
    _z_none = [m["date"] for m in mkt[-CHART_N:] if m["z1"] is None]
    _z_dates = "、".join(_z_none[:4])
    _z_note = (f"；{_z_dates} 样本不完整、Z 置空，折线在该日断开，悬浮显示「—（样本不完整）」"
               if _z_none else "")
    _z_leg = (f"<span>{_z_dates} 样本不完整、Z 置空，悬浮显示「—（样本不完整）」</span>"
              if _z_none else "")
    o.append(f"<div class='card'><h2><span class='no'>{cn()}</span>第一层份额与指数：找背离</h2>"
             "<div class='desc'>只统计第一层（汇金系 + 证金系主战场）的宽基合计份额。"
             "份额逆着指数走、且斜率变陡，是承接最直接的图形证据。"
             f"第一层共 {len(l1)} 只：最新交易日样本 <b>{_l1_present}/{len(l1)}</b>"
             f"（监控池 {last.get('n')}/{last.get('n_all')}{' 均有数据' if _l1_ok else ''}），{comp}；"
             "缺失日仍展示，但合计只是部分样本，不能当完整市场流量。"
             f"图表只画最近 {CHART_N} 个交易日（库内共 {len(mkt)} 日）。"
             "悬浮可看当日份额、规模（份额×净值）、净申购、Z 与沪深300 对照约值（右轴）。</div>")
    o.append(chart_combo(mkt))
    o.append("<div class='legend'><span>左轴＝第一层合计份额（亿份）；"
             "右轴＝沪深300 还原点位（仅作走势对照，不参与信号评分）</span>"
             + _z_leg + "</div>")
    o.append("</div>")

    # 3 净申购 + Z
    o.append(f"<div class='card'><h2><span class='no'>{cn()}</span>第一层每日净申购与滚动 Z 阈值</h2>"
             f"<div class='desc'>柱=每日净申购，紫线=滚动 60 日 Z-Score（Z 截尾 ±20；"
             f"图中右轴仅显示 ±{Z_PLOT_RANGE:g}，超出 ±{Z_PLOT_RANGE:g} 的极值在图上压平，悬浮可看原始值），"
             f"橙色虚线为 {Z_L1} / {Z_L3} 阈值。"
             f"用 Z 而不是绝对金额，是为了消除规模膨胀带来的阈值失真。只画最近 {CHART_N} 个交易日{_z_note}。</div>")
    o.append(chart_flow_z(mkt))
    o.append("</div>")

    # 4 预警
    # 3 期货席位（中信期货 · 中金所前 20 会员口径）
    fu = futpanel[-1] if futpanel else {}
    _fut_rows = [
        ("IH", "上证50", "ih"), ("IF", "沪深300", "if"),
        ("IC", "中证500", "ic"), ("IM", "中证1000", "im"),
        ("合计", "四品种合计", "total"),
    ]
    o.append(f"<div class='card'><h2><span class='no'>{cn()}</span>股指期货席位 · 中信期货净空头</h2>"
             "<div class='desc'>净空头＝持卖单−持买单（手），正数＝净空、负数＝净多。"
             "取中信期货席位在 IH/IF/IC/IM 各合约的前 20 会员持仓，<b>同品种多合约合并</b>"
             "（换月迁移属正常，看品种合计而非单合约）。"
             "「—」表示当日未进前 20 会员，并非 0 持仓。"
             "该席位常被视作机构套保动向的参考窗口，<b>净空上升＝套保需求增加</b>；"
             "它是与 ETF 份额<b>独立</b>的衍生品端数据源。252 日分位只用当日之前。"
             "<b>名义口径提示</b>：合计行是四品种「手」的简单相加，未按合约乘数"
             "（IH/IF 300 元/点，IC/IM 200 元/点）折算名义金额，仅作方向参考。</div>")
    o.append("<div class='scroll'><table><thead><tr><th class='l'>品种</th><th class='l'>对应指数</th>"
             "<th>净空头（手）</th><th>252日分位</th><th class='l'>档位</th></tr></thead><tbody>")
    for _code, _name, _key in _fut_rows:
        _v = fu.get(_key)
        _q = fu.get(_key + "_q")
        if _v is None:
            _vt, _qtxt, _tag = "—", "—", "<span class='tag t-no'>无数据</span>"
        else:
            _vt = "{:+,.0f}".format(_v)
            _qtxt = "{}%".format(fmt(_q, 0)) if _q is not None else "—"
            if _q is None:
                _tag = "<span class='tag t-no'>样本不足</span>"
            elif _q >= 85:
                _tag = "<span class='tag t-critical'>净空高位</span>"
            elif _q <= 15:
                _tag = "<span class='tag t-ok'>净空低位</span>"
            else:
                _tag = "<span class='tag t-no'>中性</span>"
        _code_txt = (f"<b>{_code}</b><span class='muted' style='font-size:10px'> 未折算名义</span>"
                     if _code == "合计" else f"<b>{_code}</b>")
        o.append(f"<tr><td class='l'>{_code_txt}</td><td class='l muted'>{_name}</td>"
                 f"<td>{_vt}</td><td>{_qtxt}</td><td class='l'>{_tag}</td></tr>")
    o.append("</tbody></table></div>")
    o.append("<div class='legend'><span>数据源：中金所每日前 20 会员持仓（经 Quant/Database 的 fut_holding 转换）</span>"
             "<span>该席位持仓是其全部客户合计，不等于国家队自身仓位</span>"
             "<span>仅供观察，不构成投资建议</span></div></div>")

    # 资金流证据组合卡（原"席位×份额背离"，改为证据强弱而非意图判断）
    dv = diverg[-1] if diverg else {}
    _quad = {
        "in_up":  ("现货流入 · 空头增加", "t-warn"),
        "in_dn":  ("现货流入 · 空头回落", "t-ok"),
        "out_up": ("现货流出 · 空头增加", "t-critical"),
        "out_dn": ("现货流出 · 空头回落", "t-no"),
    }
    _grade = {
        "strong": ("证据较强", "t-ok", "未见明显套利/对冲动因，但来源仍不可识别"),
        "mid":    ("证据中等", "t-warn", "存在 1 种机械性解释，方向性被削弱"),
        "weak":   ("证据较弱", "t-critical", "存在 ≥2 种机械性解释，不宜作方向依据"),
    }
    _qt, _qcls = _quad.get(dv.get("quad"), ("—", "t-no"))
    _gt, _gcls, _gnote = _grade.get(dv.get("grade"), ("—", "t-no", "数据不足，不判断"))
    _mech = dv.get("mech") or []
    o.append("<div class='card'><h2><span class='no'>{}</span>资金流证据组合 · 份额 × 席位 × 期权</h2>"
             "<div class='desc'>把三个<b>独立数据源</b>对齐：ETF 份额（谁在申赎）、"
             "中信期货席位净空头（谁在对冲）、期权持仓（是否存在 gamma 对冲压力）。"
             "下表每行为截至该日的 5 日滚动窗口，展示最近 10 个交易日。"
             "<b>本卡不给「看多/看空」结论</b>——三个序列都是全体参与者合计，"
             "无法识别单一主体意图。份额增加至少有四种来源，其中三种与看多无关，"
             "见下方「无法排除的解释」。证据强弱＝扣掉可识别的机械性解释之后还剩多少方向性含义。</div>".format(cn()))
    o.append("<div class='kpis' style='grid-template-columns:repeat(4,1fr);margin-bottom:12px'>")
    o.append(f"<div class='kpi'><div class='lab'>观察象限 · {last['date']}</div>"
             f"<div class='val'><span class='tag {_qcls}'>{_qt}</span></div>"
             f"<div class='note'>只描述现象，不推断意图</div></div>")
    o.append(f"<div class='kpi'><div class='lab'>证据强弱</div>"
             f"<div class='val'><span class='tag {_gcls}'>{_gt}</span></div>"
             f"<div class='note'>{_gnote}</div></div>")
    o.append(f"<div class='kpi'><div class='lab'>5日净申购</div>"
             f"<div class='val'>{'—' if dv.get('flow_w') is None else sgn(dv['flow_w'],1)}<small>亿</small></div>"
             f"<div class='note'>第一层合计</div></div>")
    o.append(f"<div class='kpi'><div class='lab'>5日Δ净空头</div>"
             f"<div class='val'>{'—' if dv.get('dshort_w') is None else '{:+,.0f}'.format(dv['dshort_w'])}<small>手</small></div>"
             f"<div class='note'>中信期货四品种合计（手数简单相加，未折算名义）</div></div>")
    o.append("</div>")
    o.append("<div class='scroll'><table><thead><tr><th class='l'>日期</th><th>5日净申购<br>(亿)</th>"
             "<th>5日Δ净空<br>(手)</th><th>5日均溢价<br>(%)</th><th>call持仓Δ<br>(张)</th>"
             "<th>put持仓Δ<br>(张)</th><th class='l'>象限</th><th class='l'>证据</th></tr></thead><tbody>")
    for r in diverg[-10:][::-1]:
        _qd = _quad.get(r.get("quad"), ("—", "t-no"))
        if r.get("call_w") is None or r.get("put_w") is None:
            _gd = ("证据不足", "t-no", "call/put 缺失，无法排除 gamma 对冲")
        else:
            _gd = _grade.get(r.get("grade"), ("—", "t-no", ""))
        _f = lambda v, nd=1: "—" if v is None else ("{:+,.{p}f}".format(v, p=nd))
        o.append(f"<tr><td class='l muted'>{r['date']}</td>"
                 f"<td class='{'up' if (r.get('flow_w') or 0)>0 else 'down'}'>{_f(r.get('flow_w'))}</td>"
                 f"<td>{'—' if r.get('dshort_w') is None else '{:+,.0f}'.format(r['dshort_w'])}</td>"
                 f"<td>{_f(r.get('prem_w'), 3)}</td>"
                 f"<td>{'—' if r.get('call_w') is None else '{:+,.0f}'.format(r['call_w'])}</td>"
                 f"<td>{'—' if r.get('put_w') is None else '{:+,.0f}'.format(r['put_w'])}</td>"
                 f"<td class='l'><span class='tag {_qd[1]}'>{_qd[0]}</span></td>"
                 f"<td class='l'><span class='tag {_gd[1]}'>{_gd[0]}</span></td></tr>")
    o.append("</tbody></table></div>")
    o.append("<div class='desc' style='margin:12px 0 0'><b>无法排除的解释（份额增加可能来自）：</b><br>"
             "① <b>做市商 gamma 对冲</b>——市场大量买入认购期权，做市商被迫卖出这些认购、处于短 gamma 状态，"
             "为对冲 delta 必须<b>买入现货</b>。此时份额增加是<b>机械性</b>的，与看多无关，"
             "而同期另一批人做空股指反而可能是真看空。<br>"
             "② <b>申购套利</b>——ETF 溢价时，授权参与者申购新份额并卖出期货锁价，"
             "表现为「份额增 + 期货空增」，同样零方向性含义。<br>"
             "③ <b>联接基金申购</b>——散户借道联接基金买入，份额增加但主体与国家队无关。<br>"
             "④ <b>做市商库存</b>——为提供流动性被动持有的份额。<br>"
             "<b>本卡能做的只有排除法</b>：溢价≤0 时申购套利动机弱；call 持仓未明显激增时 gamma 对冲压力小。"
             "但「谁在买」这个问题，<b>用聚合数据无法回答</b>。</div>")
    o.append("<div class='legend'><span>溢价＝收盘价相对净值的偏离，>0 存在申购套利动机；"
             "call/put 缺失显示「—」，该日证据降级为「证据不足」（无法排除 gamma 对冲）</span>"
             "<span>期权持仓变化只比同到期月合约，剔除到期滚出</span>"
             "<span>净空头与期权持仓均为全体参与者合计，非国家队专属</span>"
             "<span>5日Δ净空为四品种手数简单相加，未按乘数折算名义金额，仅作方向参考</span></div></div>")

    o.append(f"<div class='card'><h2><span class='no'>{cn()}</span>三类信号与系统闸门</h2>"
             "<div class='desc'>三档不是严重程度，而是三种资金形态：<b>一类·托底</b>=下跌后放量承接（含急跌与阴跌）；"
             "<b>二类·逆势</b>=连跌三天仍在买；<b>三类·异常大额</b>=单日净申购偏离常态 5 个标准差（不看涨跌方向）。"
             "核心宽基创近一年 99 分位只做市场级标记，不单独生成 ETF 级信号。"
             "计数按标签分别统计，同一 ETF-日可同时命中多类，去重后的信号事件总数见卡 14。</div>"
             "<div class='kpis' style='grid-template-columns:repeat(3,1fr);margin-bottom:0'>")
    l1_tags = [r for c in series for r in series[c] if any(t == "托底·一类" for t, _ in r["tags"])]
    l3_tags = [r for c in series for r in series[c] if any(t == "异常大额·三类" for t, _ in r["tags"])]
    l1_tags.sort(key=lambda r: r["date"])
    l3_tags.sort(key=lambda r: r["date"])
    l2_tags = [r for c in series for r in series[c] if any(t == "逆势·二类" for t, _ in r["tags"])]
    l2_tags.sort(key=lambda r: r["date"])
    gate_days = [m for m in mkt if m.get("gate_ok")]
    o.append(f"<div class='kpi'><div class='lab'>一类（疑似托底）</div>"
             f"<div class='val'>{len(l1_tags)}<small>次</small></div>"
             f"<div class='note'>覆盖 {len({r['date'] for r in l1_tags})} 个交易日　·　"
             f"最近 {l1_tags[-1]['date'] if l1_tags else '—'}</div></div>")
    o.append(f"<div class='kpi'><div class='lab'>二类（逆势）</div>"
             f"<div class='val'>{len(l2_tags)}<small>次</small></div>"
             f"<div class='note'>覆盖 {len({r['date'] for r in l2_tags})} 个交易日 · 最近 {l2_tags[-1]['date'] if l2_tags else '—'}</div></div>")
    o.append(f"<div class='kpi'><div class='lab'>三类（异常大额）</div>"
             f"<div class='val'>{len(l3_tags)}<small>次</small></div>"
             f"<div class='note'>最近 {l3_tags[-1]['date'] if l3_tags else '—'}　Z "
             f"{fmt(l3_tags[-1]['z'],2) if l3_tags else '—'}</div></div>")
    core_break = [m for m in mkt if m["core_pctl_break"]]
    o.append(f"<div class='kpi'><div class='lab'>系统级盘口闸门</div>"
             f"<div class='val'>{len(gate_days)}<small>次</small></div>"
             f"<div class='note'>{gate_days[-1]['date'] if gate_days else '—'}"
             f"　·　需 ≥2 只 T1 达标且含 300/A500/50　·　300+50 分位突破 {len(core_break)} 次</div></div>")
    o.append("</div></div>")

    # 5 最新日明细
    o.append(f"<div class='card'><h2><span class='no'>{cn()}</span>最新交易日明细 · {last['date']}</h2>"
             "<div class='desc'>Z 为稳健 Z（中位数/MAD）；「日内低点」是 (Low−前收)/前收，一类预警看它而不是收盘涨跌幅；"
             "急跌/阴跌后的反弹日改看前 5 日或前 20 日累计跌幅，避免漏报（尤其尾盘拉红）。"
             "入场列显示「命中/有效·需2」；尾盘或溢价缺失的标的显示「—」并自动降级；"
             "T2 仅作观察，不参与入场/退出判定。</div>"
             "<div class='scroll'><table>"
             "<thead><tr><th class='l'>代码</th><th class='l'>名称</th><th>层</th>"
             "<th>总份额</th><th>净申购</th><th>Z</th><th>成交<br>倍数</th><th>基准<br>指数</th><th>日内<br>低点</th>"
             "<th>溢价</th><th>尾盘<br>倍率</th><th>尾盘<br>涨跌</th><th>基差Δ<br>pp</th><th>入场</th><th>退出</th><th class='l'>标记</th></tr></thead><tbody>")
    for r in last_rows:
        tags = "".join(f"<span class='tag {c}'>{t}</span>" for t, c in r["tags"]) or "<span class='muted'>—</span>"
        tcls = "tier1" if r["tier"] == 1 else ("tier2" if r["tier"] == 2 else "tier3")
        if r["tier"] == 1:
            _need_title = (" title='有效项不足 2/2，无法判定'" if r["evalid"] < 2 else "")
            _entry_cell = (f"<td class='{'up' if r['eok'] else 'muted'}'{_need_title}>"
                           f"{r['entry']}/{r['evalid']}·需2</td>")
            _exit_cell = (f"<td class='{r['exit'] >= EXIT_NEED and 'down' or 'muted'}'>"
                          f"{r['exit']}/3</td>")
        else:
            _entry_cell = "<td class='muted'>—</td>"
            _exit_cell = "<td class='muted'>—</td>"
        if r.get("has_tail"):
            _tail_cells = (f"<td>{fmt(r['tail_ratio'], 2)}</td>"
                           f"<td class='{cls(r['tail_ret'])}'>{pct(r['tail_ret'])}</td>")
        else:
            _tail_cells = "<td class='muted'>—</td><td class='muted'>—</td>"
        o.append(f"<tr><td class='l muted'>{r['code']}</td><td class='l'>{esc(r['name'])}</td>"
                 f"<td><span class='tag {tcls}'>{r['tier']}</span></td>"
                 f"<td>{fmt(r['shares'],0)}</td>"
                 f"<td class='{cls(r['flow'])}'>{r['flow']:+,.1f}</td>"
                 f"<td class='{cls(r['z'])}'>{fmt(r['z'],2)}</td>"
                 f"<td>{fmt(r['vr'],2)}</td>"
                 f"<td class='{cls(r['px'])}'>{('—' if r['tier'] == 2 else pct(r['px']))}</td>"
                 f"<td class='{cls(r['low'])}'>{pct(r['low'])}</td>"
                 f"<td>{r['premium']:+.2f}%</td>"
                 f"{_tail_cells}"
                 f"<td class='{cls(r['basis'])}'>{fmt(r['basis'],0)}</td>"
                 f"{_entry_cell}{_exit_cell}"
                 f"<td class='l'>{tags}</td></tr>")
    o.append("</tbody></table></div>")
    o.append("<div class='legend'><span>入场需 ETF 级证据 2/2 全中（尾盘＋溢价）；「—」=缺数据，「·需2」=有效项不足</span>"
             "<span>T2 仅作观察，不参与入场/退出矩阵</span>"
             "<span>尾盘/溢价缺失时不显示为 0，避免被误读为已触发</span></div>")
    uni_name = lambda c: universe.get(c, {}).get('name', c)
    _t2 = sorted([(r["date"], c, r["flow"]) for c in series for r in series[c]
                  if any(t == "T2吸筹" for t, _ in r["tags"])])[-3:]
    if _t2:
        o.append("<div class='desc' style='margin:10px 0 0;font-size:11.5px;color:#7b8391'>"
                 "<b>T2 观察（不计入信号；下列为近期日度净申赎金额，非 T2 阈值事件）</b>："
                 + "；".join(f"{d} {esc(uni_name(c))} {v:+.1f} 亿" for d, c, v in _t2)
                 + "　—　规模约为 T1 的 1/26，只作央企主题动向参考</div>")
    o.append("</div>")

    # 6 热力图
    o.append(f"<div class='card'><h2><span class='no'>{cn()}</span>近 12 个交易日净申购热力</h2>"
             "<div class='desc'>红=净申购，绿=净赎回；二层标的名右侧带「2」。"
             "数值按整数显示，显示为 0 的格子表示单日净申赎绝对值不足 0.5 亿（颜色仍反映方向）；"
             "小基金请以卡 7 金额为准。</div><div class='hmwrap'><table class='heat'>")
    o.append("<thead><tr><th class='l'>名称</th>" + "".join(f"<th>{d[5:]}</th>" for d in hd) + "</tr></thead><tbody>")
    for code in l1 + l2:
        if code not in series:
            continue
        nm = esc(universe[code]["name"]) + ("<span class='muted' style='font-size:10px'> 2</span>"
                                            if universe[code]["tier"] == 2 else "")
        o.append(f"<tr><td class='name'>{nm}<span class='muted' style='font-size:11px'> {code}</span></td>")
        for d in hd:
            r = pos[code].get(d)
            if r is None:
                o.append("<td class='muted'>—</td>")
                continue
            bg, fg = heat_color(r["flow"], hcap)
            _ftxt = "0" if abs(r["flow"]) < 0.5 else f"{r['flow']:+,.0f}"
            o.append(f"<td style='background:{bg};color:{fg}'>{_ftxt}</td>")
        o.append("</tr>")
    o.append("</tbody></table></div>")
    o.append("<div class='legend'><span>格子数值为整数显示；显示为 0 可能是 ±0.5 亿以内的小额净申赎，颜色保留方向</span>"
             "<span><i class='sw' style='background:rgba(214,69,69,0.72);display:inline-block;width:26px;height:8px;border-radius:2px;vertical-align:middle;margin-right:5px'></i>大额净申购</span>"
             "<span><i class='sw' style='background:rgba(23,147,95,0.72);display:inline-block;width:26px;height:8px;border-radius:2px;vertical-align:middle;margin-right:5px'></i>大额净赎回</span></div></div>")

    # 7 去向
    o.append(f"<div class='card'><h2><span class='no'>{cn()}</span>窗口内资金去向</h2>"
             f"<div class='desc'>窗口 {win[0]['date']} ~ {win[-1]['date']}（{win_days} 个交易日）。"
             "按层级拆。第一层是托底信号的<b>全部输入</b>；第二层只做辅助观察、不进信号；"
             "第三层（社保/养老金/大基金）目前库里没有对应 ETF，故不列出——即便纳入，按设计也不参与托底判定。</div>"
             "<table><thead><tr><th class='l'>层级</th><th>净申购（亿元）</th><th>占比</th><th class='l'>条形</th></tr></thead><tbody>")
    for k in sorted(bucket, key=lambda x: -bucket[x]):
        v = bucket[k]
        share = v / bt * 100
        o.append(f"<tr><td class='l'>{k}</td><td class='{cls(v)}'>{v:+,.0f}</td><td>{share:.1f}%</td>"
                 f"<td class='l'><span style='display:inline-block;height:9px;border-radius:3px;"
                 f"width:{max(2,share*3.2):.0f}px;background:{'#d64545' if v>0 else '#17935f'};opacity:.75'></span></td></tr>")
    o.append("</tbody></table></div>")

    # 8 倒挂 + 剥离
    # 规模变化归因：放在窗口内资金去向之后
    au = aumattr[-1] if aumattr else {}
    _win20 = aumattr[-20:]
    _sum_d = sum(r["d_aum"] for r in _win20 if r.get("d_aum") is not None)
    _sum_se = sum(r["share_eff"] for r in _win20 if r.get("share_eff") is not None)
    _sum_pe = sum(r["price_eff"] for r in _win20 if r.get("price_eff") is not None)
    o.append("<div class='card'><h2><span class='no'>{}</span>规模变化归因 · 份额 vs 价格</h2>"
             "<div class='desc'>第一层宽基规模＝Σ(份额×净值)。日变化严格拆成两部分："
             "<b>份额贡献＝Δ份额×当日净值</b>（真金白银申赎），"
             "<b>价格贡献＝前日份额×Δ净值</b>（净值涨跌），两者之和恒等于规模变化。"
             "只统计两日都在的标的，避免缺标的日的规模跳变被误算成资金流。"
             "<b>份额涨而价格跌＝真金白银托底；价格涨而份额跌＝被动上涨、有人在赎回。</b>"
             "「份额贡献占比」＝|份额贡献| / (|份额贡献|+|价格贡献|)，表示规模变化的绝对贡献占比，"
             "不是净变化贡献率。</div>".format(cn()))
    o.append("<div class='kpis' style='grid-template-columns:repeat(3,1fr);margin-bottom:12px'>")
    o.append(f"<div class='kpi'><div class='lab'>近20日规模变化</div>"
             f"<div class='val'>{sgn(_sum_d,0)}<small>亿</small></div>"
             f"<div class='note'>第一层合计，仅两日都在的标的</div></div>")
    o.append(f"<div class='kpi'><div class='lab'>其中 · 份额贡献</div>"
             f"<div class='val {'up' if _sum_se>0 else 'down'}'>{sgn(_sum_se,0)}<small>亿</small></div>"
             f"<div class='note'>真金白银申赎</div></div>")
    o.append(f"<div class='kpi'><div class='lab'>其中 · 价格贡献</div>"
             f"<div class='val {'up' if _sum_pe>0 else 'down'}'>{sgn(_sum_pe,0)}<small>亿</small></div>"
             f"<div class='note'>净值涨跌带来的规模变化</div></div>")
    o.append("</div>")
    o.append("<div class='scroll'><table><thead><tr><th class='l'>日期</th><th>规模变化</th>"
             "<th>份额贡献</th><th>价格贡献</th><th>份额贡献<br>占比</th><th class='l'>性质</th></tr></thead><tbody>")
    for r in aumattr[-10:][::-1]:
        d, se, pe = r.get("d_aum"), r.get("share_eff"), r.get("price_eff")
        if d is None:
            o.append(f"<tr><td class='l muted'>{r['date']}</td><td colspan='5' class='l muted'>—</td></tr>")
            continue
        share = (abs(se) / (abs(se) + abs(pe)) * 100) if (abs(se) + abs(pe)) > 1e-9 else 0.0
        if se > 0 and pe < 0:
            tag = "<span class='tag t-ok'>份额托底·价格跌</span>"
        elif se < 0 and pe > 0:
            tag = "<span class='tag t-warn'>份额流出·价格涨</span>"
        elif se > 0 and pe >= 0:
            tag = "<span class='tag t-critical'>量价齐升</span>"
        elif se < 0 and pe <= 0:
            tag = "<span class='tag t-no'>量价齐跌</span>"
        else:
            tag = "<span class='tag t-no'>中性</span>"
        o.append(f"<tr><td class='l muted'>{r['date']}</td>"
                 f"<td>{sgn(d,1)}</td><td class='{'up' if se>0 else 'down'}'>{sgn(se,1)}</td>"
                 f"<td class='{'up' if pe>0 else 'down'}'>{sgn(pe,1)}</td>"
                 f"<td>{share:.0f}%</td><td class='l'>{tag}</td></tr>")
    o.append("</tbody></table></div></div>")

    o.append(f"<div class='card'><h2><span class='no'>{cn()}</span>倒挂监控与底仓有效性</h2>"
             "<div class='desc'>只有<b>未被联接基金污染、且未过期</b>的底仓才能用倒挂法。"
             f"剥离判据：匿名大户与母 ETF 联接基金持有份额偏差 ε&lt;{FEEDER_EPS:.0f}% 即剔除；"
             "底仓停用条件：隐身超过 1 个季度。"
             "<b>缺口只在底仓报告期之后计算</b>——拿后验才知道的持仓去比先验历史，会造出根本不存在的倒挂。</div>"
             "<div class='scroll'><table>")
    o.append("<thead><tr><th class='l'>代码</th><th class='l'>名称</th><th>底仓<br>亿份</th><th>报告期</th>"
             "<th>披露/入库</th><th>联接基金<br>亿份</th><th>ε</th><th>最新总份额</th><th>实时最低</th>"
             "<th>实时缺口</th><th>事后缺口</th><th class='l'>状态</th></tr></thead><tbody>")
    for a in inv:
        eps = next((f"{x['eps']:.2f}%" for x in strips if x["etf"] == a["code"]), "—")
        st_cls = "t-critical" if (a["gap"] or 0) > 0 else (
            "t-ok" if a["anchor"] > 0 else "t-no")
        vis = "" if a["visible"] or not a["anchor"] else " · 未到可用日"
        av = (a["published_at"] or "—") + (" / " + a["available_at"] if a["available_at"] and a["available_at"] != a["published_at"] else "")
        o.append(f"<tr><td class='l muted'>{a['code']}</td><td class='l'>{esc(a['name'])}</td>"
                 f"<td>{fmt(a['anchor'],2)}</td><td class='muted'>{a['period']}</td>"
                 f"<td class='muted'>{av}</td>"
                 f"<td>{fmt(a['feeder'],2)}</td><td class='muted'>{eps}</td>"
                 f"<td>{fmt(a['cur'],2)}</td><td>{fmt(a['low_rt'],2)}</td>"
                 f"<td class='{'up' if (a['max_gap_rt'] or 0) > 0 else 'muted'}'>{sgn(a['max_gap_rt'],2,'—')}</td>"
                 f"<td class='muted'>{sgn(a['max_gap'],2,'—') if a['max_gap'] != a['max_gap_rt'] else '—'}</td>"
                 f"<td class='l'><span class='tag {st_cls}'>{esc(a['status'])}{vis}</span></td></tr>")
    if not inv:
        o.append("<tr><td colspan='12' class='l muted'>暂无底仓：<code>data/etf_holders.csv</code> 为空。"
                 "需录入最近一期季报的十大持有人（汇金/证金实名核验 + 联接基金），倒挂模块才能工作。</td></tr>")
    o.append("</tbody></table></div>")
    if strips:
        o.append("<div class='desc' style='margin:12px 0 0'><b>本次剥离：</b>" +
                 "；".join(f"{esc(x['etf'])} 的「{esc(x['holder'])}」{x['raw']:.2f} 亿份 ≈ 联接基金 "
                          f"{x['feeder']:.2f} 亿份（ε={x['eps']:.2f}%），已剔除" for x in strips) + "</div>")
    if splits:
        _sp_parts = []
        for c, ds in splits.items():
            for _sd, _sr in ds:
                _per = next((a["period"] for a in inv if a["code"] == c and a.get("period")), "")
                _gate = f"仅拆分日 &gt; 底仓报告期（{_per}）才折算" if _per else "仅拆分日 &gt; 底仓报告期才折算"
                _sp_parts.append(
                    f"{esc(universe.get(c,{}).get('name',c))} 于 {_sd} 发生 1:{_sr:g} 拆分，"
                    f"底仓按 {_sr:g} 系数折算（乘以 {_sr:g}；{_gate}），当日净申购显式置 0")
        if _sp_parts:
            o.append("<div class='desc' style='margin:8px 0 0'><b>折算复权：</b>" +
                     "；".join(_sp_parts) + "</div>")
    # 分开显示：红色=要人工处理；灰色=已自动处理，留档备查
    act = [x for x in warnings if x.get("level") == "action"]
    inf = [x for x in warnings if x.get("level") != "action"]
    if act:
        w = "；".join(f"{esc(x['code'])} {x['date']}：{esc(x['msg'])}" for x in act[:6])
        o.append(f"<div class='banner' style='margin:12px 0 0;background:#fdecec;border-color:#f0c2c2;"
                 f"border-left-color:#bf3b2e;color:#8a2320'><b>待处理 {len(act)} 条</b>　{w}</div>")
    if inf:
        w = "；".join(f"{esc(x['code'])} {x['date']} {esc(x['msg'])}" for x in inf[:8])
        more = f"　等 {len(inf)} 条" if len(inf) > 8 else ""
        o.append(f"<div class='desc' style='margin:10px 0 0;font-size:11.5px;color:#7b8391'>"
                 f"<b>已自动处理 {len(inf)} 项</b>（折算复权 / 缺失日补零；"
                 f"补零仅用于延展示意，完整性仍按卡 17 规则处理）：{w}{more}</div>")
    o.append("</div>")

    # 7b 份额位置与估算底仓（替代实名倒挂）
    pos_rows = compute_position(series, universe)
    if pos_rows:
        n_low = sum(1 for p in pos_rows if p["rank"] <= 25)
        n_high = sum(1 for p in pos_rows if p["rank"] >= 80)
        o.append(f"<div class='card'><h2><span class='no'>{cn()}</span>份额位置与估算底仓</h2>"
                 "<div class='desc'>实名倒挂依赖的十大持有人已停披（2026-05 新规：年报/中报不再披露），"
                 "改用三个可日频更新的代理：<b>近 3 年分位</b>、<b>距区间峰值回撤</b>、"
                 "<b>估算底仓</b>（最后一次 ≥50 亿大额建仓后 20 日内的份额高点）。"
                 f"当前 <b>{n_low}</b> 只处于低位（≤25% 分位）、<b>{n_high}</b> 只处于高位（≥80%）。"
                 "<b>这是估计，不是持仓</b>——只能说明大资金在不在，不能说明是谁。"
                 "无 ≥50 亿单次大额建仓记录的标的改用<b>全期累计口径</b>估算（数值右上角标『累』）；"
                 "锚点为估算底仓对应的份额高点日，若建仓后 20 日窗口未走完，则以截至最新交易日的最高份额暂估；"
                 "锚点超过 250 个交易日标『旧』并给出累计口径备选。</div>"
                 "<div class='scroll'><table>"
                 "<thead><tr><th class='l'>名称</th><th>当前份额</th><th>3年<br>分位</th>"
                 "<th>区间峰值</th><th>距峰值</th><th>估算底仓</th><th>底仓缺口</th>"
                 "<th>大额建仓<br>次数/累计</th><th class='l'>状态</th></tr></thead><tbody>")
        for p in pos_rows:
            if p["gap_est"] is None:
                gap_s = "—"
            else:
                gp = p["gap_est"] / p["est"] * 100 if p["est"] else 0.0
                gap_s = (f"<span title=\"缺 {p['gap_est']:+.1f} 亿份\">{gp:+.1f}%</span>")
            big_s = (f"{p['big_n']} 次 / 全期 {p['cum_all']:+,.0f} 亿"
                     if p["big_n"] == 0 else f"{p['big_n']} / {p['big_cum']:+,.0f} 亿")
            if p["est"] is None:
                est_s = ("<span title='全期最大单笔净申购仅 "
                         f"{p['max_flow']:+.1f} 亿，未达 50 亿门槛，无建仓脉冲可锚定'>—</span>")
            else:
                _t = f"锚点 {p['est_date']}，距今 {p['est_age']} 个交易日"
                if p.get("est_stale") and p.get("alt_est") and p["alt_est"] != p["est"]:
                    _ap = p["alt_gap"] / p["alt_est"] * 100 if p["alt_est"] else 0.0
                    _t += (f"；主口径已偏旧，累计口径备选 {p['alt_est']:,.0f}"
                           f"（缺口 {_ap:+.1f}%）")
                _x = "<sup style='color:#c98a2e'>累</sup>" if p.get("est_kind") == "accum" else ""
                _y = "<sup style='color:#bf3b2e'>旧</sup>" if p.get("est_stale") else ""
                est_s = f"<span title='{_t}'>{p['est']:,.0f}{_x}{_y}</span>"
            o.append(f"<tr><td class='l'>{esc(p['name'])}"
                     f"<span class='muted' style='font-size:11px'> {p['code']}</span></td>"
                     f"<td>{p['cur']:,.0f} 亿份</td>"
                     f"<td class='{cls(p['rank']-50)}'>{p['rank']:.0f}%</td>"
                     f"<td class='muted'>{p['peak']:,.0f}<span style='font-size:10px'> {p['peak_date'][2:]}</span></td>"
                     f"<td class='{cls(p['dd'])}'>{p['dd']:+.1f}%</td>"
                     f"<td>{est_s}</td>"
                     f"<td class='muted'>{gap_s}</td>"
                     f"<td class='muted'>{big_s}</td>"
                     f"<td class='l'><span class='tag {p['cls']}'>{esc(p['status'])}</span></td></tr>")
        o.append("</tbody></table></div>"
                 "<div class='legend'><span>分位＝当前份额在近 750 个交易日中的百分位</span>"
                 "<span>估算底仓缺口 &gt;0 表示当前份额已低于该底仓</span>"
                 "<span>低位 + 深回撤 = 大资金可能已撤</span>"
                 "<span>「累」＝无单次 ≥50 亿建仓记录，改用全期累计口径估算；"
                 "锚点为份额高点日，20 日窗口未走完时按最新最高份额暂估；「旧」＝锚点超过 250 个交易日</span></div></div>")
    gate = ("<span class='tag t-critical'>系统级托底异动</span>" if last.get("gate_ok")
            else "<span class='tag t-no'>仅标的级观察</span>")
    _t1_codes = [r["code"] for r in last_rows if r["tier"] == 1]
    _cov = {}
    for c in _t1_codes:
        for row in series[c]:
            if (row.get("tail_share") or 0) > 0:
                _cov[row["date"]] = _cov.get(row["date"], 0) + 1
    # 只认覆盖率 ≥80% 的交易日：残缺日（如只有 1/15 只）不能当矩阵基准
    _need = max(1, int(len(_t1_codes) * 0.8))
    _tail_days = sorted(d for d, n in _cov.items() if n >= _need)
    mat_date = _tail_days[-1] if _tail_days else last["date"]
    mat_rows = [row for c in _t1_codes for row in series[c] if row["date"] == mat_date]
    _lag = (mat_date != last["date"])
    _note = (f"本表基于 <b>{mat_date}</b>（最近一个盘口数据完整的交易日）"
             + (f"；最新交易日 {last['date']} 的盘口尚未发布" if _lag else "") + "。")
    _basis_missing = [r["name"] for r in mat_rows
                      if r["tier"] == 1 and r.get("basis") is None
                      and (universe.get(r["code"], {}).get("future") or "")]
    _basis_note = (f"{'、'.join(_basis_missing)} 在本表日（{mat_date}）基差缺失，"
                   "显示 –（基差不计分，不影响命中）。" if _basis_missing else "")
    o.append(f"<div class='card'><h2><span class='no'>{cn()}</span>盘口双向验证矩阵 · 动态降级</h2>"
             "<div class='desc'><b>只把 ETF 级证据计入判定</b>：尾盘、溢价各一项，须 <b>2/2 全中</b>。"
             "基差与偏度属于<b>市场级</b>变量（同一期货品种下多只 ETF 取值完全相同），"
             "灰列里只作背景参考、不参与计分——否则 1 个变量会被重复算成 7 份证据。"
             "尾盘数据未发布的标的显示「无法判定」，不显示「未触发」。"
             f"本表日<b>一类·放量承接</b>达标 {last.get('gate_n',0)} 只{gate}"
             f"<br>{_note}"
             "　<b>仅列第一层</b>——T2 央企主题没有入场语义，不参与本矩阵。"
             f"{_basis_note}</div>"
             "<div class='scroll'><table>"
             "<thead><tr><th class='l'>名称</th><th class='l'>层</th>"
             "<th>尾盘</th><th>溢价</th><th>基差</th><th>偏度</th><th>有效</th><th>命中</th>"
             "<th>放量<br>折价</th><th>压单</th><th>Z≤-2</th><th>退出</th><th class='l'>结论</th></tr></thead><tbody>")
    for r in mat_rows:
        if r["tier"] != 1:
            continue
        ser5 = series[r["code"]][-5:]
        x5 = max((x["exit"] for x in ser5), default=0)

        def ck(ok):
            return f"<span class='chk {'up' if ok else 'muted'}'>{'✓' if ok else '×'}</span>"

        f = r["efac"]
        mr = r.get("mkt_ref") or {}
        e = [f.get("tail"), f.get("prem"), mr.get("basis"), mr.get("skew")]
        x = r["x"]

        if r["eneed"] is None:
            verdict = (f"<span class='muted' title='仅 {r['evalid']} 项因子有数据，非成长宽基不判定'>无法判定</span>")
        elif r["eok"]:
            verdict = "<span class='tag t-critical'>入场验证通过</span>"
        else:
            verdict = "<span class='muted'>未触发</span>"
        if r["exit"] >= EXIT_NEED and x5 >= EXIT_NEED:
            verdict += "<span class='tag t-exit'>弱退出观察</span>"

        def ckb():
            """基差格：悬浮显示年化基差水平与变化方向（升水收窄 / 贴水加深）"""
            cell = ckm(e[2])
            ann, chg = r.get("basis_ann"), r.get("basis")
            if ann is None or chg is None:
                return f"<span title='本表日无可用基差（基差不计分）'>{cell}</span>"
            y = ann - chg
            if abs(chg) < 0.05:
                word, chg_txt = "持平", "0.0"
            elif y >= 0 > ann:
                word = "转贴水"
                chg_txt = f"{chg:+.1f}"
            elif y < 0 <= ann:
                word = "转升水"
                chg_txt = f"{chg:+.1f}"
            elif ann > 0:
                word = "升水收窄" if chg < 0 else "升水走阔"
                chg_txt = f"{chg:+.1f}"
            else:
                word = "贴水加深" if chg < 0 else "贴水收敛"
                chg_txt = f"{chg:+.1f}"
            return (f"<span title=\"年化基差 {y:+.1f}% → {ann:+.1f}%"
                    f"（{word} {chg_txt}pp）\">{cell}</span>")

        def ckm(v):
            """市场级因子：成立显示 ❗（只提示，不计分）"""
            if v is None:
                return "<span class='chk muted'>–</span>"
            return (f"<span class='chk {'up' if v else 'muted'}'>"
                    f"{'❗' if v else '×'}</span>")
        def ckn(v):
            if v is None:
                return "<span class='chk muted'>–</span>"
            return ck(v)

        o.append(f"<tr><td class='l'>{esc(r['name'])}</td><td class='l muted'>T{r['tier']}</td>"
                 f"<td>{ckn(e[0])}</td><td>{ckn(e[1])}</td>"
                 f"<td class='muted'>{ckb()}</td><td class='muted'>{ckm(e[3])}</td>"
                 f"<td class='muted'>{r['evalid']}</td>"
                 f"<td class='{r['eok'] and 'up' or ''}'>{r['entry']}"
                 f"<span class='muted'>/{r['evalid']}</span></td>"
                 f"<td>{ck(x[0])}</td><td>{ck(x[1])}</td><td>{ck(x[2])}</td>"
                 f"<td class='{r['exit']>=EXIT_NEED and 'down' or ''}'>{r['exit']}/3</td>"
                 f"<td class='l'>{verdict}</td></tr>")
    o.append("</tbody></table></div>")
    o.append("<div class='legend'><span>✓ = ETF 级条件成立（计分）　× = 不成立　– = 无数据　<b>❗ = 市场级条件成立（只提示，不计分）</b></span>"
             f"<span>尾盘托底＝倍率≥{TAIL_RATIO:g} 且尾盘涨跌≥0（或从日低反弹 0.8%），且当日基准涨跌≤{ENTRY_PX_MAX:g}%</span>"
             f"<span>尾盘压单＝倍率≥{TAIL_RATIO:g} 且尾盘涨跌&lt;0</span>"
             "<span>基差负值＝贴水走阔</span>"
             "<span>退出 x/3 统计放量折价、压单、Z≤-2 三项；弱退出确认由 T+1 盘前回写至 T 日行</span></div></div>")

    # 10 历史信号
    def sig_table(rows):
        out = ["<div class='scroll'><table>",
               "<thead><tr><th class='l'>日期</th><th class='l'>名称</th><th>层</th><th>净申购<br>亿元</th>"
               "<th>Z</th><th>成交倍数</th><th>基准指数<br>（当日）</th><th>评分</th><th class='l'>标记</th></tr></thead><tbody>"]
        for r in rows:
            tags = "".join(f"<span class='tag {c}'>{t}</span>" for t, c in r["tags"])
            _pxtxt = "—" if r["tier"] == 2 else pct(r["px"])
            _pxtitle = ""
            _is_l1 = any(t == "托底·一类" for t, _ in r["tags"])
            _bits = [f"日内低点 {r['low']:+.2f}%"]
            if r.get("p5") is not None:
                _bits.append(f"前5日 {r['p5']:+.2f}%")
            if r.get("p20") is not None:
                _bits.append(f"前20日 {r['p20']:+.2f}%")
            if _is_l1:
                _why = []
                if r.get("lvl1_low"):
                    _why.append("日内低点≤-1%")
                if r.get("lvl1_dropped"):
                    _why.append("前5/20日累计跌幅达标")
                _title_txt = "触发：" + (" + ".join(_why) if _why else "—") + "；" + "，".join(_bits)
                _pxtitle = f" title='{_title_txt}'"
                if r["px"] > 0:
                    _pxtxt += f"<sup title='{_title_txt}'>†</sup>"
            elif _bits:
                _joined = "，".join(_bits)
                _pxtitle = f" title='{_joined}'"
            out.append(f"<tr><td class='l muted'>{r['date']}</td><td class='l'>{esc(r['name'])}</td>"
                       f"<td class='muted'>T{r['tier']}</td>"
                       f"<td class='{cls(r['flow'])}'>{r['flow']:+,.1f}</td>"
                       f"<td class='{cls(r['z'])}'>{fmt(r['z'],2)}</td>"
                       f"<td>{fmt(r['vr'],2)}</td>"
                       f"<td class='{cls(r['px'])}'{_pxtitle}>{_pxtxt}</td>"
                       f"<td>{r['score']:.0f}</td><td class='l'>{tags}</td></tr>")
        out.append("</tbody></table></div>")
        return "".join(out)

    o.append(f"<div class='card'><h2><span class='no'>{cn()}</span>历史信号（{len(key_all)} 条）</h2>"
             "<div class='desc'>评分把「指数下跌」算作加分项，上涨日的信号永远排不进来。"
             "故拆成两榜：左看下跌承接，右看放量金额，各取 8 条。"
             f"<b>展示范围</b>：①、②各展示前 8 条，③展示合计前 8 个事件日；"
             f"标题中的 {len(key_all)} 条为去重后的 ETF-日信号事件总数，"
             f"卡 6 的 {len(l1_tags)} / {len(l2_tags)} / {len(l3_tags)} 为按标签分别计次"
             "（同一事件可重叠命中），两者口径不同。"
             "<b>† 标记</b>：当日基准指数收涨仍标「托底·一类」的行，实际触发依据可能是"
             "<b>日内低点≤-1%</b>，或<b>前 5 日/前 20 日累计跌幅达标</b>（见卡 7、卡 17）；"
             "悬浮指数可看当日低点、前 5 日/前 20 日涨跌及实际触发项，并非只看当日收盘涨跌。</div>"
             "<div style='margin:14px 0 6px;font-size:12.5px;font-weight:600;color:#3c4553'>"
             "① 下跌承接榜 · 按评分（异常度 + 放量 + 跌幅）</div>")
    o.append(sig_table(sig_key) if sig_key else "<div class='desc'>无。</div>")
    o.append("<div style='margin:18px 0 6px;font-size:12.5px;font-weight:600;color:#3c4553'>"
             "② 上涨 / 平盘大额榜 · 按净申购金额</div>")
    o.append(sig_table(big_up) if big_up else "<div class='desc'>无。</div>")
    o.append("<div style='margin:18px 0 6px;font-size:12.5px;font-weight:600;color:#3c4553'>"
             "③ 下跌承接 · 按事件日合并（同日多只只算一次，但列出全部标的）</div>")
    o.append("<div class='scroll'><table><thead><tr><th class='l'>日期</th><th>只数</th>"
             "<th class='l'>当日进钱的标的（名称 净申购亿元）</th><th>合计净申购</th>"
             "<th>最高 Z</th></tr></thead><tbody>")
    for _d, _rs in ev_rows:
        _rs = sorted(_rs, key=lambda x: -x["flow"])
        _tot = sum(x["flow"] for x in _rs)
        _names = "、".join(f"{esc(x['name'].replace('ETF',''))} {x['flow']:+.0f}" for x in _rs[:6])
        if len(_rs) > 6: _names += f" 等 {len(_rs)} 只"
        _mz = max((x["z"] or 0) for x in _rs)
        o.append(f"<tr><td class='l muted'>{_d}</td><td><b>{len(_rs)}</b></td>"
                 f"<td class='l'>{_names}</td>"
                 f"<td class='{cls(_tot)}'><b>{_tot:+,.0f}</b></td>"
                 f"<td class='{cls(_mz)}'>{_mz:.2f}</td></tr>")
    o.append("</tbody></table></div></div>")

    o.append(f"<div class='card'><h2><span class='no'>{cn()}</span>最近信号</h2>"
             f"<div class='desc'>最近信号流水（仅展示最近 {len(sig_recent)} 条；完整计数与榜单见卡 14）。"
             "「入场验证」指盘口入场条件命中的观察记录，不计入一类/二类/三类信号，也不代表托底结论。</div>")
    o.append(sig_table(sig_recent))
    o.append("</div>")

    # 11 个股
    if stk:
        P, A = stk["periods"], stk["agg"]
        lt, pv = stk["latest"], stk["prev"]

        def mvv(b, p):
            return A[b].get(p, {}).get("mv", 0.0)

        def ns(b, p):
            return len(A[b].get(p, {}).get("codes", ()))

        def dsh(b):
            return sum(c["delta"] for c in stk["chg"]
                       if c["bucket"] == b and c["delta"] is not None)

        n_hj, n_zj, n_sb = ns("汇金系", lt), ns("证金系", lt), ns("社保基金", lt)
        o.append(f"<div class='card'><h2><span class='no'>{cn()}</span>个股：十大流通股东（按层归因）</h2>"
                 f"<div class='desc'>汇金/证金＝第一层，只判断托底底仓；社保持仓属第三层，"
                 f"<b>不构成托底信号</b>。样本 {n_hj+n_zj+n_sb} 只，全市场最新期 {lt}；"
                 f"各股按自己的报告期推进"
                 + (f"，其中 {len(stk['lagging'])} 家尚未披露本期："
                    + "、".join(f"{esc(c)}" for c in list(stk["lagging"])[:5])
                    if stk.get("lagging") else "")
                 + f"。回放按 <b>available_at</b> 过滤，period 只表示持仓期末。</div>")
        o.append("<div class='kpis' style='grid-template-columns:repeat(4,1fr);margin-bottom:14px'>")
        for b, lab, tier in (("汇金系", "汇金系环比", 1), ("证金系", "证金系环比", 1),
                             ("社保基金", "社保净增持（T3）", 3)):
            d = dsh(b)
            o.append(f"<div class='kpi'><div class='lab'>{lab}</div>"
                     f"<div class='val {cls(d)}'>{sgn(d)}<small>亿股</small></div>"
                     f"<div class='note'>{ns(b, lt)} 只 · {mvtxt(mvv(b, lt))}</div></div>")
        o.append(f"<div class='kpi'><div class='lab'>新进 / 退出</div>"
                 f"<div class='val'><span class='up'>{len(stk['newin'])}</span><small> / </small>"
                 f"<span class='down'>{len(stk['out'])}</span><small> 只</small></div>"
                 f"<div class='note'>第三层变动不计入托底</div></div>")
        o.append("</div>")

        o.append("<div class='mini'>")
        for b in ("汇金系", "证金系", "社保基金"):
            vals = [mvv(b, p) for p in P]
            d = dsh(b)
            o.append(f"<div class='p'><div class='t'><span>{b}</span><b>{mvtxt(vals[-1])}</b></div>"
                     f"<div class='s'>样本内市值 · 环比 <span class='{cls(d)}'>{sgn(d)} 亿股</span></div>"
                     f"{chart_mini(P, vals, BUCKET_COLOR[b])}</div>")
        o.append("</div></div>")

        def chg_rows(items):
            if not items:
                return "<tr><td colspan='5' class='l muted'>本期无</td></tr>"
            out = []
            for c in items:
                dr = "—" if c["dr"] is None else f"{c['dr']:+.2f}pct"
                out.append(f"<tr><td class='l'>{esc(c['name'])}"
                           f"<span class='muted' style='font-size:11px'> {c['code']}</span>"
                           + (" <span class='tag t-dim' style='font-size:10px'>滞后</span>"
                              if c.get("lag") else "")
                           + f"</td>"
                           f"<td class='l muted'>{c['bucket']}</td><td>{fmt(c['shares'],2,'—')}</td>"
                           f"<td class='{cls(c['delta'])}'>{sgn(c['delta'],3,'—')}</td>"
                           f"<td class='{cls(c['dr'] or 0)}'>{dr}</td></tr>")
            return "".join(out)

        head = ("<thead><tr><th class='l'>名称</th><th class='l'>机构</th>"
                "<th>持股<br>亿股</th><th>环比<br>亿股</th><th>Δ占流通</th></tr></thead><tbody>")
        o.append(f"<div class='card'><h2><span class='no'>{cn()}</span>本季增减持 · {qlabel(lt)} vs {qlabel(pv)}</h2>"
                 "<div class='desc'>按股数比，不比市值；“Δ占流通”才是媒体说的“增持 X 个百分点”。</div>"
                 "<div class='two'>")
        o.append("<div><table>" + head + chg_rows(stk["up"]) + "</tbody></table></div>")
        o.append("<div><table>" + head + chg_rows(stk["down"]) + "</tbody></table></div>")
        o.append("</div>")
        lists = list(stk["newin"]) + list(stk["out"])
        if lists:
            o.append("<div class='desc' style='margin:10px 0 4px'><b>名单进出</b>：只说明是否进入前十，"
                     "<b>不代表清仓或从零建仓</b>，不计入股数变化；带「滞后」的是本期尚未披露、按上一期计。</div>")
            o.append("<div class='scroll'><table>" + head + chg_rows(lists) + "</tbody></table></div>")
        o.append("</div>")

    # 13 连续性
    n0 = sum(1 for c in ss if ss[c]["d_cur"] >= 1)
    o.append(f"<div class='card'><h2><span class='no'>{cn()}</span>持续净申购 · 慢速建仓</h2>"
             "<div class='desc'>连续流入只说明<b>资金在进</b>，不说明<b>谁在进</b>——市场热度起来时，散户认购同样能造出连续净流入，而机构可能正在反向出货。"
             "日表与周表对<b>历史最长连胜</b>标出<b>期间指数涨跌</b>：<b>逆势</b>（指数在跌、资金仍持续进）才有承接意味，"
             "<b>顺势</b>更可能是追涨或发行建仓期。注意：表内「最长日数/最长区间/最长区间指数/最长区间性质/最长区间净申购/最长区间日均/周均」"
             "均指历史最长区间，不是当前连胜；过滤按钮按“当前连续”筛，加载时按当前连续降序排列。</div>")
    _qtab = "<button data-tab='q'>连续季 · 个股</button>" if qs else ""
    o.append("<div class='seg'><span class='lb'>维度</span>"
             "<button data-tab='d' class='on'>连续日 · ETF</button>"
             "<button data-tab='w'>连续周 · ETF</button>"
             f"{_qtab}"
             "<span class='sp'></span><span class='lb'>阈值</span>"
             "<button data-lvl='1' class='on'>≥1</button><button data-lvl='2'>≥2</button>"
             "<button data-lvl='3'>≥3</button><button data-lvl='4'>≥4</button>"
             "<button data-lvl='5'>≥5</button></div>")

    o.append("<div class='panel on' data-panel='d'><div class='scroll'><table>"
             "<thead><tr><th class='l'>代码</th><th class='l'>名称</th><th>层</th><th>当前<br>连续日</th>"
             "<th>最长<br>日数</th><th class='l'>最长区间<br>（历史）</th><th>最长区间<br>指数</th><th>最长区间<br>性质</th>"
             "<th>最长区间<br>净申购</th><th>最长区间<br>日均</th><th>最新<br>净申购</th></tr></thead><tbody>")
    for code in sorted(ss, key=lambda c: (-ss[c]["d_cur"], -ss[c]["d_best"], -ss[c]["d_avg"])):
        s = ss[code]
        r = series[code][-1]
        o.append(f"<tr data-n='{s['d_cur']}'><td class='l muted'>{code}</td>"
                 f"<td class='l'>{esc(universe[code]['name'])}</td>"
                 f"<td class='muted'>T{universe[code]['tier']}</td>"
                 f"<td class='{'up' if s['d_cur'] else 'muted'}'><b>{s['d_cur']}</b></td>"
                 f"<td>{s['d_best']}</td>"
                 f"<td class='l muted'>{s['d_from'] or '—'} → {s['d_to'] or '—'}</td>"
                 f"<td class='{cls(s['d_idx'])}'>{s['d_idx']:+.1f}%</td>"
                 f"<td><span class='tag {'t-warn' if s['d_idx'] < 0 else 't-no'}'>{'逆势' if s['d_idx'] < 0 else '顺势'}</span></td>"
                 f"<td class='{cls(s['d_amt'])}'>{s['d_amt']:+,.0f}</td>"
                 f"<td class='{cls(s['d_avg'])}'>{s['d_avg']:+,.1f}</td>"
                 f"<td class='{cls(r['flow'])}'>{r['flow']:+,.1f}</td></tr>")
    o.append("</tbody></table></div></div>")

    o.append("<div class='panel' data-panel='w'><div class='scroll'><table>"
             "<thead><tr><th class='l'>代码</th><th class='l'>名称</th><th>层</th><th>当前<br>连续周</th>"
             "<th>最长<br>周数</th><th class='l'>最长区间<br>（历史）</th><th>最长区间<br>指数</th><th>最长区间<br>性质</th>"
             "<th>最长区间<br>净申购</th><th>最长区间<br>周均</th><th>最新<br>净申购</th></tr></thead><tbody>")
    for code in sorted(ss, key=lambda c: (-ss[c]["w_cur"], -ss[c]["w_best"], -(ss[c].get("w_avg") or 0))):
        s = ss[code]
        _wi = s.get("w_idx")
        _wtxt = "—" if _wi is None else f"{_wi:+.1f}%"
        _wn = ("—" if _wi is None else
               f"<span class='tag {'t-warn' if _wi < 0 else 't-no'}'>{'逆势' if _wi < 0 else '顺势'}</span>")
        _wavg = "—" if s.get("w_avg") is None else f"{s['w_avg']:+,.1f}"
        o.append(f"<tr data-n='{s['w_cur']}'><td class='l muted'>{code}</td>"
                 f"<td class='l'>{esc(universe[code]['name'])}</td>"
                 f"<td class='muted'>T{universe[code]['tier']}</td>"
                 f"<td class='{'up' if s['w_cur'] else 'muted'}'><b>{s['w_cur']}</b></td>"
                 f"<td>{s['w_best']}</td>"
                 f"<td class='l muted'>{s.get('w_dfrom') or '—'} → {s.get('w_dto') or '—'}</td>"
                 f"<td class='{cls(_wi)}'>{_wtxt}</td>"
                 f"<td>{_wn}</td>"
                 f"<td class='{cls(s['w_amt'])}'>{s['w_amt']:+,.0f}</td>"
                 f"<td class='{cls(s.get('w_avg'))}'>{_wavg}</td>"
                 f"<td class='{cls(s.get('w_latest'))}'>{s.get('w_latest', 0):+,.1f}</td></tr>")
    o.append("</tbody></table></div></div>")
    o.append("<div class='desc' style='margin:8px 0 0;font-size:11.5px;color:#7b8391'>"
             "周表区间以起止日期显示（跨年无歧义）；「周均」＝最长周连胜区间净申购 / 周数；"
             "当前连续周仅按最近周净申购符号统计，与最长区间分开看。</div>")

    if qs:
        o.append("<div class='panel' data-panel='q'><div class='scroll'><table>"
                 "<thead><tr><th class='l'>名称</th><th class='l'>机构</th><th>层</th><th>连续<br>季</th>"
                 "<th>累计增持</th><th>累计Δ占流通</th><th class='l'>区间</th></tr></thead><tbody>")
        for c in qs:
            o.append(f"<tr data-n='{c['n']}'><td class='l'>{esc(c['name'])}"
                     f"<span class='muted' style='font-size:11px'> {c['code']}</span></td>"
                     f"<td class='l muted'>{c['bucket']}</td><td class='muted'>T{c['tier']}</td>"
                     f"<td class='up'><b>{c['n']}</b></td>"
                     f"<td class='{cls(c['dsh'])}'>{sgn(c['dsh'],3)}</td>"
                     f"<td class='{cls(c['dr'])}'>{c['dr']:+.2f}pct</td>"
                     f"<td class='l muted'>{qlabel(c['from'])} → {qlabel(c['to'])}</td></tr>")
        o.append("</tbody></table></div></div>")

    o.append(f"<div class='cnt'>当前显示 <b id='scount'>{n0}</b> 条　"
             f"<span class='muted'>（共 {len(ss)} 只 ETF、{len(qs)} 条个股连续加仓记录）</span></div></div>")


    # 15 口径
    o.append(
        f"<div class='card'><h2><span class='no'>{cn()}</span>口径与阈值 · {BUILD_VERSION}</h2>"
        "<div class='desc' style='color:#4b5563'>"
        "<b>分层</b>：T1＝汇金/证金（预警唯一输入）；T2＝国新/诚通（独立趋势通道，仅观察）；T3＝社保/养老金（不参与预警）。<br>"
        "<b>信号计数</b>：一类/二类/三类按标签分别计次，同一 ETF-日可重叠命中；去重后的信号事件总数见卡 14。<br>"
        "<b>折算清洗</b>：份额比落在白名单 {0.25, 0.5, 1.5, 2, 3, 4}（±5%）且 份额比×净值比≈1（±5%）→ "
        "回溯复权、当日净申购<b>显式置零</b>、底仓按同一比例折算。<b>白名单外</b>按观测比例复权时必须在卡 11 标注"
        "「估算，非白名单」留痕；<b>底仓门禁</b>：仅当拆分日 &gt; 底仓报告期才复权，防换季重跑二次放大。"
        "缺失日补零只用于序列延展，不改变完整性判定。<br>"
        f"<b>稳健 Z</b>＝(NetFlow − 中位数)/（1.4826×MAD），中位数取中间两观测均值；窗口为<b>截至前一日</b>的 {Z_WIN} 个观测（不含当日）；"
        "MAD 塌缩（&lt;0.6×缩尾σ）时回退缩尾 σ；Z 截尾 ±20。<br>"
        f"<b>一类</b>：Z≥{Z_L1} 且成交≥{VR_MIN:.0f}倍 且（<b>日内跌幅</b>≤{DROP_MIN:.0f}% 或 前5日跌≥{abs(DROP5):.0f}% / 前20日跌≥{abs(DROP20):.0f}%）且净申购≥20 亿；"
        f"<b>二类</b>：3 日逆势 ΣZ≥{Z_SUM3:.0f} 且累计≥30 亿；<b>三类</b>：Z≥{Z_L3}（不看涨跌方向）。"
        "<b>300+50 合计突破滚动近一年（252 日、只用当日之前）99% 分位</b>只做市场级标记，不单独生成 ETF 级信号，"
        "也不计入三类次数；样本不足 60 日时标灰不可判断。<br>"
        "<b>入场验证</b>：盘口入场矩阵（尾盘托底/正溢价等 ETF 级证据）命中的观察记录，仅作验证，不等同于一类/二类/三类信号。<br>"
        f"<b>T2 通道</b>（仅观察，不进信号列表）：5 日增幅≥{T2_S5:.0f}% 且累计≥{T2_AMT5:.1f} 亿，或 20 日≥{T2_S20:.0f}% 且≥{T2_AMT20:.1f} 亿"
        "（增幅与绝对额须同时达标，防小基金百分比误报）。T2 规模约为 T1 的 1/26、事件稀疏且聚集，无法做统计评估，"
        "因此只列观察不入信号；卡 7 所列 T2 观察为近期日度净申赎示例，非阈值事件。<br>"
        "<b>盘口降级</b>：ETF 级证据仅「尾盘」「溢价」两项，须 <b>2/2 全中</b>；基差、偏度属市场级变量，只作背景、不计分。"
        "尾盘或溢价缺失时该标的显示「—/数据不足/无法判定」，不以 0 或「未触发」代替；"
        "成长宽基（588000/159915）无对应期指/期权时仍按 2/2 判定；成长宽基出现折价净申购"
        "（溢价&lt;0 且净申购&gt;0）时，信号权重×0.5 并标记「成长降权」。<br>"
        "<b>尾盘方向</b>：tail_ratio≥1.5 且 tail_ret≥0（或从日低反弹 0.8%）＝托底；tail_ret&lt;0＝压单；"
        f"尾盘证据仅在当日基准涨跌≤{ENTRY_PX_MAX:g}% 时计入。"
        "<b>同源约束</b>：反弹幅度必须同源——ETF 场内价对 ETF 低点，或指数对指数，混用会被折溢价拉偏。<br>"
        f"<b>弱退出两阶段</b>：T 日尾盘只出「疑似观察」（放量折价＋压单，且前 5 日涨幅&gt;0，不含当日 Z）；"
        f"T+1 盘前用已公布的 <b>T 日 Z</b>（连续 2 日均需退出形态≥2/3 且含 Z≤{EXIT_Z:g}）＋规模锁"
        f"（2 日净赎回≤{EXIT_SIZE:.0f} 亿或份额降≥1.5%）确认；结果回写 T 日行，<b>全链路不含未来数据</b>。"
        "矩阵中的「退出 x/3」统计放量折价、压单、Z≤−2 三项。<br>"
        "<b>个股</b>：只对两期均可见的同一持有人比较股数；「新进/退出名单」不计入净增持股数。<br>"
        "<b>完整性</b>：某日缺标的即 <code>is_complete=False</code>，该日合计只作展示，<b>Z、分级、滚动分位一律置空</b>，"
        "也不进入后续 252 日窗口；<code>expected_n</code> 按 <code>list_date/delist_date</code> 计算，上市前不算缺失。<br>"
        f"<b>倒挂</b>：总份额 &lt; 有效实名底仓 → 减持下限 = 缺口；剥离（ε&lt;{FEEDER_EPS:.0f}%）或过期（&gt;1 季）即停用。<br>"
        "<b>盲区</b>：份额增加不等于国家队买入；大宗转让与竞价卖出都不改变总份额；资管/互换通道不显名。"
        "</div></div>"
    )

    # 末 官方持仓基准快照（2025 年报，最后一份实名披露）
    _snap = [
        ("510300", "华泰柏瑞沪深300ETF", 736.9, 83.0, 3502.6),
        ("510310", "易方达沪深300ETF", 562.9, 85.5, 2563.7),
        ("510330", "华夏沪深300ETF", 422.8, 89.1, 2038.9),
        ("159919", "嘉实沪深300ETF", 357.8, 87.7, 1727.1),
        ("510050", "华夏上证50ETF", 487.6, 86.1, 1514.0),
        ("510500", "南方中证500ETF", 144.7, 75.9, 1098.0),
        ("512100", "南方中证1000ETF", 221.7, 86.4, 682.6),
        ("159915", "易方达创业板ETF", 170.2, 54.0, 542.2),
    ]
    o.append("<div class='card'><h2><span class='no'>{}</span>国家队官方持仓基准 · 2025 年报快照</h2>"
             "<div class='desc'><b>2026-05 新规后 ETF 年报/中报停披十大持有人</b>，这是最后一份实名快照"
             "（2025-12-31 期末，2026-03 披露）。实名底仓已断供，上方「份额位置」用的是代理，"
             "这张表是代理指标的<b>参照锚</b>——只能说明历史上国家队在哪些 ETF、占多少，"
             "<b>不能当作当前持仓</b>。下表列的是监控池内的 8 只，年报全口径为 18 只 / 3,692 亿份 / 15,193 亿元。</div>".format(cn()))
    o.append("<div class='scroll'><table><thead><tr><th class='l'>代码</th><th class='l'>名称</th>"
             "<th>汇金系+诚通份额（亿份）</th><th>占该ETF总份额</th><th>年末市值（亿元）</th></tr></thead><tbody>")
    for _c, _n, _sh, _pc, _mv in _snap:
        o.append(f"<tr><td class='l muted'>{_c}</td><td class='l'>{_n}</td>"
                 f"<td>{_sh:,.1f}</td><td>{_pc:.1f}%</td><td>{_mv:,.1f}</td></tr>")
    o.append("</tbody></table></div>")
    o.append("<div class='legend'><span>份额＝2025 年报期末前十名持有人中汇金投资+汇金资管+诚通系合计</span>"
             "<span>市值＝份额 × 2025-12-31 收盘价，不含分红再投，不是成本</span>"
             "<span>该表为静态快照，不随每日数据更新</span></div></div>")

    o.append("<script>(function(){"
             "var tab='d',lvl=1;"
             "var panels=[].slice.call(document.querySelectorAll('[data-panel]'));"
             "var rows=[].slice.call(document.querySelectorAll('tr[data-n]'));"
             "var cnt=document.getElementById('scount');"
             "document.querySelectorAll('[data-panel] tbody').forEach(function(tb){"
             "var rs=[].slice.call(tb.querySelectorAll('tr[data-n]'));"
             "rs.sort(function(a,b){return (+b.getAttribute('data-n'))-(+a.getAttribute('data-n'));});"
             "rs.forEach(function(r){tb.appendChild(r);});});"
             "function apply(){"
             "panels.forEach(function(p){p.style.display=p.getAttribute('data-panel')===tab?'':'none';});"
             "var n=0;"
             "rows.forEach(function(tr){"
             "var p=tr.closest('[data-panel]');"
             "var ok=p&&p.getAttribute('data-panel')===tab&&(+tr.getAttribute('data-n'))>=lvl;"
             "tr.style.display=ok?'':'none';if(ok)n++;});"
             "if(cnt)cnt.textContent=n;}"
             "document.querySelectorAll('[data-tab]').forEach(function(b){"
             "b.addEventListener('click',function(){tab=b.getAttribute('data-tab');"
             "document.querySelectorAll('[data-tab]').forEach(function(x){x.classList.toggle('on',x===b);});"
             "apply();});});"
             "document.querySelectorAll('[data-lvl]').forEach(function(b){"
             "b.addEventListener('click',function(){lvl=+b.getAttribute('data-lvl');"
             "document.querySelectorAll('[data-lvl]').forEach(function(x){x.classList.toggle('on',x===b);});"
             "apply();});});"
             "apply();})();</script>")

    o.append(f"<footer><b>{BUILD_VERSION} 修订</b>：仅修正展示、口径/生成逻辑、缺失值/提示框与可访问性，"
             "未改动原始数据。<br>数据来源：交易所每日基金份额、基金定期报告（含≥20% 单一投资者披露）、"
             "上市公司季报十大流通股东、<a href='https://data.eastmoney.com/gjdcg/' style='color:#3d5a80'>东方财富重要机构持股</a>。"
             "仅用于观察与复盘，不构成投资建议。<br>"
             "重跑：<code>python build.py</code>　·　自检：<code>python selftest.py</code>"
             "　·　换数据：编辑 <code>data/*.csv</code></footer>")
    o.append("<div id='tip'></div>")
    o.append("""<script>
(function(){
  var tip=document.getElementById('tip');
  if(!tip) return;
  function fmt(v, suffix){
    if(v===null || v===undefined) return '\\u2014';
    return v + (suffix || '');
  }
  function show(sv, e){
    var L=+sv.dataset.l, pw=+sv.dataset.pw, n=+sv.dataset.n;
    var S=sv._series || (sv._series=JSON.parse(sv.dataset.series));
    var p=(e.touches && e.touches.length) ? e.touches[0] : e;
    var r=sv.getBoundingClientRect();
    var vx=(p.clientX-r.left)/r.width*sv.viewBox.baseVal.width;
    var i=Math.round((vx-L)/pw*(n-1));
    i=Math.max(0, Math.min(n-1, i));
    var d=S[i], dt=d[0];
    if(dt.length===6) dt='20'+dt.substr(0,2)+'-'+dt.substr(2,2)+'-'+dt.substr(4,2);
    var h='<b>'+dt+'</b>';
    if(d.length>=5){
      h+='<br>份额 '+fmt(d[1],' 亿份')+'　规模 '+fmt(d[2],' 亿元');
      h+='<br>净申购 '+fmt(d[3],' 亿元')+'　Z '+((d[4]===null || d[4]===undefined) ? '\\u2014（样本不完整）' : d[4]);
      if(d.length>=6) h+='<br>沪深300 还原对照 约 '+fmt(d[5],' 点（右轴）');
    }else{
      h+='<br>净申购 '+fmt(d[1],' 亿元')+'　Z '+((d[2]===null || d[2]===undefined) ? '\\u2014（样本不完整）' : d[2]);
    }
    tip.innerHTML=h; tip.style.display='block';
    var x=p.clientX+14, y=p.clientY+14;
    if(x+230>window.innerWidth) x=p.clientX-230;
    if(y+90>window.innerHeight) y=p.clientY-90;
    tip.style.left=x+'px'; tip.style.top=y+'px';
  }
  document.querySelectorAll('svg.chart').forEach(function(sv){
    sv.addEventListener('mousemove', function(e){ show(sv, e); });
    sv.addEventListener('touchstart', function(e){ show(sv, e); }, {passive:true});
    sv.addEventListener('touchmove', function(e){ show(sv, e); }, {passive:true});
    sv.addEventListener('mouseleave', function(){ tip.style.display='none'; });
    sv.addEventListener('touchend', function(){ tip.style.display='none'; });
  });
})();
</script>""")
    o.append("</div></body></html>")
    return "".join(o), inv, last_rows, win_flow


# ---------------------------------------------------------------- 输出
def write_csvs(series, mkt, inv, last_rows, stk=None, force=None, futpanel=None,
               diverg=None, aumattr=None):
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "市场日汇总.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["日期", "第一层净申购", "第二层净申购", "300+50净申购", "合计成交额",
                    "一层合计份额", "指数涨跌%", "Z(一层)", "净流入只数", "预警级别",
                    "实际只数", "应为只数", "核心实际", "核心应为", "是否完整"])
        for m in mkt:
            w.writerow([m["date"], round(m["flow1"], 2), round(m["flow2"], 2),
                        round(m["flow_core"], 2), round(m["amount"], 2),
                        round(m["shares1"], 2), round(m["px"], 2),
                        None if m["z1"] is None else round(m["z1"], 3),
                        m["n_pos"], m["lvl"],
                        m["n"], m["n_all"], m["core_n"], m["core_all"],
                        "完整" if m["is_complete"] else "部分"])

    with open(os.path.join(OUT, "指标明细.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["日期", "代码", "名称", "层", "总份额", "Δ份额", "净申购", "净值", "净值涨跌%",
                    "Z", "成交额", "20日均额", "成交倍数", "基准指数%", "日内低点%", "溢价%",
                    "尾盘占比%", "尾盘倍率", "尾盘涨跌%", "基差bp", "偏度bp", "入场命中", "有效项", "退出",
                    "评分", "标记"])
        for code in series:
            for r in series[code]:
                w.writerow([r["date"], r["code"], r["name"], r["tier"], r["shares"],
                            round(r["d_shares"], 3), round(r["flow"], 2), r["nav"],
                            round(r["nav_chg"], 2), None if r["z"] is None else round(r["z"], 3),
                            round(r["amount"], 2),
                            None if r["amt_ma20"] is None else round(r["amt_ma20"], 2),
                            None if r["vr"] is None else round(r["vr"], 3),
                            round(r["px"], 2), round(r["low"], 2), round(r["premium"], 3),
                            round(r["tail_share"], 1),
                            None if r["tail_ratio"] is None else round(r["tail_ratio"], 2),
                            round(r["tail_ret"], 2),
                            None if r["basis"] is None else round(r["basis"], 1),
                            None if r["skew"] is None else round(r["skew"], 1),
                            r["entry"], r["evalid"], r["exit"], r["score"],
                            "|".join(t for t, _ in r["tags"])])

    with open(os.path.join(OUT, "信号流水.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["日期", "代码", "名称", "层", "净申购", "Z", "成交倍数", "基准指数%", "评分", "标记"])
        for code in series:
            for r in series[code]:
                if r["tags"]:
                    w.writerow([r["date"], r["code"], r["name"], r["tier"], round(r["flow"], 2),
                                None if r["z"] is None else round(r["z"], 2),
                                None if r["vr"] is None else round(r["vr"], 2),
                                round(r["px"], 2), r["score"],
                                "|".join(t for t, _ in r["tags"])])

    with open(os.path.join(OUT, "监控日报.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["代码", "名称", "层", "总份额", "净申购", "Z", "成交倍数", "基准指数%",
                    "溢价%", "入场", "退出", "评分", "标记"])
        for r in last_rows:
            w.writerow([r["code"], r["name"], r["tier"], r["shares"], round(r["flow"], 2),
                        None if r["z"] is None else round(r["z"], 2),
                        None if r["vr"] is None else round(r["vr"], 2),
                        round(r["px"], 2), round(r["premium"], 2),
                        r["entry"], r["exit"], r["score"],
                        "|".join(t for t, _ in r["tags"])])

    with open(os.path.join(OUT, "倒挂监控.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["代码", "名称", "底仓", "报告期", "披露日", "可用日", "联接基金", "最新总份额",
                    "实时最低", "实时缺口", "事后缺口", "状态"])
        for a in inv:
            w.writerow([a["code"], a["name"], round(a["anchor"], 2), a["period"],
                        a["published_at"] or "", a["available_at"] or "",
                        round(a["feeder"], 2), round(a["cur"], 2),
                        None if a["low_rt"] is None else round(a["low_rt"], 2),
                        None if a["max_gap_rt"] is None else round(a["max_gap_rt"], 2),
                        None if a["max_gap"] is None else round(a["max_gap"], 2), a["status"]])


    if force:
        with open(os.path.join(OUT, "力度面板.csv"), "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["日期", "沪深300流通市值(亿)", "头部4只规模(亿)", "头部4只占流通市值%",
                        "一层规模(亿)", "一层占流通市值%", "5日净申购(亿)", "5日bp",
                        "20日净申购(亿)", "20日bp", "头部4只占一层规模%",
                        "head_pct分位", "l1_pct分位", "bp5分位", "bp20分位", "cr4分位"])
            for r in force:
                def rv(k, nd=2):
                    return None if r.get(k) is None else round(r[k], nd)
                w.writerow([r["date"], rv("cap"), rv("head_aum"), rv("head_pct", 3),
                            rv("l1_aum"), rv("l1_pct", 3), rv("f5"), rv("bp5"),
                            rv("f20"), rv("bp20"), rv("cr4", 1),
                            rv("head_pct_q", 0), rv("l1_pct_q", 0), rv("bp5_q", 0),
                            rv("bp20_q", 0), rv("cr4_q", 0)])

    if futpanel:
        with open(os.path.join(OUT, "期货席位.csv"), "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["日期", "IH净空头", "IF净空头", "IC净空头", "IM净空头", "四品种合计",
                        "IH分位", "IF分位", "IC分位", "IM分位", "合计分位"])
            for r in futpanel:
                def fv(k, nd=0):
                    return None if r.get(k) is None else round(r[k], nd)
                w.writerow([r["date"], fv("ih"), fv("if"), fv("ic"), fv("im"), fv("total"),
                            fv("ih_q"), fv("if_q"), fv("ic_q"), fv("im_q"), fv("total_q")])

    if diverg:
        with open(os.path.join(OUT, "席位份额背离.csv"), "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["日期", "5日净申购(亿)", "5日净空变化(手)", "当日净空头(手)",
                        "5日均溢价(%)", "call持仓Δ(张)", "put持仓Δ(张)",
                        "象限", "证据强弱", "可识别的机械性解释"])
            for r in diverg:
                w.writerow([r["date"],
                            None if r.get("flow_w") is None else round(r["flow_w"], 2),
                            None if r.get("dshort_w") is None else round(r["dshort_w"], 0),
                            None if r.get("short") is None else round(r["short"], 0),
                            None if r.get("prem_w") is None else round(r["prem_w"], 4),
                            None if r.get("call_w") is None else round(r["call_w"], 0),
                            None if r.get("put_w") is None else round(r["put_w"], 0),
                            r.get("quad") or "", r.get("grade") or "",
                            "|".join(r.get("mech") or [])])

    if aumattr:
        with open(os.path.join(OUT, "规模变化归因.csv"), "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["日期", "第一层规模(亿)", "规模变化", "份额贡献", "价格贡献", "覆盖只数", "是否完整"])
            for r in aumattr:
                def av(k, nd=2):
                    return None if r.get(k) is None else round(r[k], nd)
                w.writerow([r["date"], av("aum"), av("d_aum"), av("share_eff"), av("price_eff"),
                            r.get("n", 0), "完整" if r.get("is_complete") else "部分"])


def write_stock_csv(stk):
    if not stk:
        return
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "个股增减持.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["报告期", "代码", "名称", "机构", "层", "类型", "持股", "环比",
                    "占流通%", "Δ占流通pct", "市值"])
        for c in sorted(stk["chg"], key=lambda x: -(x["delta"] or 0)):
            w.writerow([stk["latest"], c["code"], c["name"], c["bucket"], c["tier"], c["kind"],
                        round(c["shares"], 3) if c["shares"] is not None else None,
                        None if c["delta"] is None else round(c["delta"], 3),
                        None if c["ratio"] is None else round(c["ratio"], 2),
                        None if c["dr"] is None else round(c["dr"], 2), round(c["mv"], 2)])


def write_xlsx(series, mkt, inv, universe, stk=None):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    hdr_fill = PatternFill("solid", fgColor="1F2937")
    hdr_font = Font(color="FFFFFF", bold=True, size=10.5)
    thin = Side(style="thin", color="E5E8EF")
    border = Border(bottom=thin)
    wb = Workbook()

    ws = wb.active
    ws.title = "说明"
    lines = [
        (f"国家队资金入场与退出监控 {BUILD_VERSION}", ""),
        ("", ""),
        ("分层", "T1 汇金/证金＝托底信号唯一来源；T2 国新/诚通/外管局＝辅助；T3 社保/养老金＝不入信号"),
        ("标的池", "15 只：9 只传统宽基 + 3 只中证 A500 头部 + 3 只央企主题"),
        ("窗口", f"{mkt[0]['date']} ~ {mkt[-1]['date']}，{len(mkt)} 个交易日"),
        ("", ""),
        ("阈值", f"Z≥{Z_L1} 且成交≥{VR_MIN:.0f}倍 且（日内跌幅≤{DROP_MIN:.0f}% 或 前5日≤{DROP5:.0f}% / 前20日≤{DROP20:.0f}%）→ 一类（净申购≥20亿）"),
        ("", f"连续3日逆势且ΣZ≥{Z_SUM3:.0f} → 二类；Z≥{Z_L3} → 三类（300+50 滚动252日99%分位仅市场级标记，不生成ETF信号）"),
        ("", "稳健Z窗口截至前一日；分位只用当日之前，样本<60日标灰"),
        ("", "时间语义：全部信号 0 前瞻；弱退出确认 T+1 发布但只用 T 日数据，且当日必须 Z≤-2"),
        ("", "倒挂缺口仅在底仓报告期之后计算；底仓需 identity_status=verified 才算实名底仓"),
        ("", "完整性：缺标的当日 z1/lvl/score/分位置空，不进统计；expected_n 按 list_date 计算"),
        ("", "底仓回放：先按 available_at 过滤，再取最新报告期；新期未披露时回退到旧期"),
        ("", "盘口：ETF级仅尾盘、溢价2/2全中；基差/偏度只作背景不计分；成长宽基缺期指/期权仍按 2/2"),
        ("", "系统级闸门：同日 ≥2 只 T1 达标且含 300/A500/50 才升级播报"),
        ("", f"弱退出：T日尾盘出「疑似观察」→ T+1 盘前用连续2日形态+规模锁确认"),
        ("", "折算：白名单{0.25,0.5,1.5,2,3,4}命中且份额比×净值比≈1 → 复权+当日置零+底仓×k（须 split>底仓期）"),
        ("", "白名单外按观测比例复权须标注「估算，非白名单」留痕；缺失日补零仅延展示意，不改完整性判定"),
        ("", "成长降权：成长宽基折价净申购（溢价<0 且净申购>0）信号权重×0.5；弱退出确认回写 T 日行"),
        ("", "个股：期次从 stock_reports 推导；缺披露表→未核验，不从持仓行反推"),
        ("", f"联接基金剥离：ε<{FEEDER_EPS:.0f}%；底仓过期(>1季)停用倒挂法"),
        ("", ""),
        ("盲区", "份额增加≠国家队买入；大宗转让不改份额；资管/互换通道不显名"),
        ("免责", "仅为公开数据观察，不构成投资建议"),
    ]
    for i, (a, b) in enumerate(lines, 1):
        ws.cell(i, 1, a).font = Font(bold=(i == 1), size=13 if i == 1 else 10.5,
                                     color="111827" if i == 1 else "374151")
        ws.cell(i, 2, b).alignment = Alignment(wrap_text=True, vertical="top")
        ws.cell(i, 2).font = Font(size=10.5, color="4B5563")
    ws.column_dimensions["A"].width = 12
    ws.column_dimensions["B"].width = 104

    def sheet(name, headers, rows, widths):
        s = wb.create_sheet(name)
        for j, h in enumerate(headers, 1):
            c = s.cell(1, j, h)
            c.fill, c.font = hdr_fill, hdr_font
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        for i, row in enumerate(rows, 2):
            for j, v in enumerate(row, 1):
                c = s.cell(i, j, v)
                c.font = Font(size=10.5)
                c.border = border
                if isinstance(v, (int, float)):
                    c.number_format = "#,##0.00"
        s.row_dimensions[1].height = 30
        s.freeze_panes = "A2"
        for j, w in enumerate(widths, 1):
            s.column_dimensions[get_column_letter(j)].width = w
        return s

    sheet("市场日汇总",
          ["日期", "第一层净申购", "第二层净申购", "300+50净申购", "成交额", "一层份额",
           "指数涨跌%", "Z(一层)", "净流入只数", "级别", "实际只数", "应为只数",
           "核心实际", "核心应为", "是否完整"],
          [[m["date"], round(m["flow1"], 2), round(m["flow2"], 2), round(m["flow_core"], 2),
            round(m["amount"], 2), round(m["shares1"], 2), round(m["px"], 2),
            None if m["z1"] is None else round(m["z1"], 3), m["n_pos"], m["lvl"],
            m["n"], m["n_all"], m["core_n"], m["core_all"],
            "完整" if m["is_complete"] else "部分"] for m in mkt],
          [12, 14, 14, 14, 12, 12, 11, 10, 11, 7, 10, 10, 10, 10, 10])

    rows = []
    for code in series:
        for r in series[code]:
            rows.append([r["date"], r["code"], r["name"], r["tier"], round(r["shares"], 2),
                         round(r["d_shares"], 3), round(r["flow"], 2), r["nav"],
                         round(r["nav_chg"], 2), None if r["z"] is None else round(r["z"], 3),
                         round(r["amount"], 2),
                         None if r["amt_ma20"] is None else round(r["amt_ma20"], 2),
                         None if r["vr"] is None else round(r["vr"], 3),
                         round(r["px"], 2), round(r["low"], 2), round(r["premium"], 3),
                         round(r["tail_share"], 1),
                         None if r["tail_ratio"] is None else round(r["tail_ratio"], 2),
                         round(r["tail_ret"], 2),
                         None if r["basis"] is None else round(r["basis"], 1),
                         None if r["skew"] is None else round(r["skew"], 1),
                         r["entry"], r["evalid"], r["exit"], r["score"],
                         "|".join(t for t, _ in r["tags"])])
    sheet("指标明细",
          ["日期", "代码", "名称", "层", "总份额", "Δ份额", "净申购", "净值", "净值涨跌%", "Z",
           "成交额", "20日均额", "成交倍数", "基准指数%", "日内低点%", "溢价%", "尾盘占比%",
           "尾盘倍率", "尾盘涨跌%", "基差bp", "偏度bp", "入场命中", "有效项", "退出", "评分", "标记"],
          rows, [12, 9, 24, 5, 11, 10, 10, 9, 10, 8, 10, 10, 9, 9, 10, 8, 10, 9, 9, 8, 8, 9, 8, 6, 6, 24])

    srows = [[r["date"], r["code"], r["name"], r["tier"], round(r["flow"], 2),
              None if r["z"] is None else round(r["z"], 2),
              None if r["vr"] is None else round(r["vr"], 2),
              round(r["px"], 2), r["score"], "|".join(t for t, _ in r["tags"])]
             for c in series for r in series[c] if r["tags"]]
    sheet("信号流水", ["日期", "代码", "名称", "层", "净申购", "Z", "成交倍数", "基准指数%", "评分", "标记"],
          srows, [12, 9, 24, 5, 11, 8, 10, 9, 7, 26])

    sheet("倒挂监控",
          ["代码", "名称", "底仓", "报告期", "披露日", "可用日", "联接基金", "最新总份额",
           "实时最低", "实时缺口", "事后缺口", "状态"],
          [[a["code"], a["name"], round(a["anchor"], 2), a["period"],
            a["published_at"] or "", a["available_at"] or "",
            round(a["feeder"], 2), round(a["cur"], 2),
            None if a["low_rt"] is None else round(a["low_rt"], 2),
            None if a["max_gap_rt"] is None else round(a["max_gap_rt"], 2),
            None if a["max_gap"] is None else round(a["max_gap"], 2), a["status"]]
           for a in inv],
          [9, 24, 11, 12, 12, 12, 12, 14, 12, 12, 12, 22])

    if stk:
        sheet("个股持仓",
              ["报告期", "代码", "名称", "行业", "机构", "股东名称", "持股", "占流通%", "期末价", "市值",
               "披露日", "入库日", "来源"],
              [[r["period"], r["code"], r["name"], r["industry"], BUCKET[r["htype"]], r["holder"],
                round(r["shares"], 3), round(r["ratio"], 2), round(r["price"], 2),
                round(r["shares"] * r["price"], 2),
                r["published_at"], r["available_at"], r["source"]] for r in stk["rows"]],
              [12, 9, 16, 12, 11, 30, 11, 9, 9, 12, 12, 12, 34])
        rp = os.path.join(DATA, "stock_reports.csv")
        if os.path.exists(rp):
            with open(rp, encoding="utf-8-sig") as f:
                rr = list(csv.DictReader(f))
            sheet("个股披露",
                  ["代码", "报告期", "披露日", "入库日", "来源"],
                  [[x["code"], x["period"], x.get("published_at", ""),
                    x.get("available_at", ""), x.get("source_url", "")] for x in rr],
                  [9, 12, 12, 12, 34])
        sheet("个股增减持",
              ["报告期", "代码", "名称", "机构", "层", "类型", "持股", "环比", "占流通%",
               "Δ占流通pct", "市值"],
              [[stk["latest"], c["code"], c["name"], c["bucket"], c["tier"], c["kind"],
                None if c["shares"] is None else round(c["shares"], 3),
                None if c["delta"] is None else round(c["delta"], 3),
                None if c["ratio"] is None else round(c["ratio"], 2),
                None if c["dr"] is None else round(c["dr"], 2), round(c["mv"], 2)]
               for c in sorted(stk["chg"], key=lambda x: -(x["delta"] or 0))],
              [12, 9, 16, 11, 5, 8, 10, 11, 9, 12, 11])

    path = os.path.join(OUT, "国家队监测台账.xlsx")
    wb.save(path)
    return path



MOBILE_CSS = """
@media (max-width:680px){
  .wrap{padding:16px 12px 40px}
  h1{font-size:20px}
  .sub{font-size:12px;line-height:1.55}
  .kpis{grid-template-columns:1fr 1fr;gap:8px;margin-bottom:12px}
  .kpi{padding:10px 11px;border-radius:9px}
  .kpi .val{font-size:19px}
  .kpi .lab{font-size:11px;margin-bottom:5px}
  .kpi .note{font-size:10.5px}
  .card{padding:12px 12px 10px;border-radius:10px;margin-bottom:12px}
  .card h2{font-size:13.5px}
  .card .desc{font-size:11.5px;margin:3px 0 9px}
  .banner{font-size:12px;padding:9px 11px;margin-bottom:12px}
  table{font-size:11.5px}
  th,td{padding:6px 7px}
  .heat td,.heat th{padding:4px 3px;font-size:10.5px}
  .heat td.name{font-size:11px;padding-left:5px}
  .legend{font-size:11px;gap:9px}
  .seg button{font-size:11.5px;padding:4px 9px}
  .mini{grid-template-columns:1fr 1fr}
  .chartwrap{overflow-x:auto;-webkit-overflow-scrolling:touch}
  svg.chart{min-width:620px}
  #tip{white-space:normal;max-width:calc(100vw - 24px)}
}
"""


def for_mobile(page):
    """手机端排版：宽表横向滚动、大图可平移，避免模块把整页撑宽。"""
    page = page.replace("</style>", MOBILE_CSS + "</style>", 1)
    page = re.sub(r"<table>[\s\S]*?</table>",
                  lambda m: '<div class="scroll">' + m.group(0) + "</div>", page)
    page = re.sub(r'<svg class="chart"[\s\S]*?</svg>',
                  lambda m: '<div class="chartwrap">' + m.group(0) + "</div>", page)
    return page


def main():
    universe = load_universe()
    rows = load_daily()
    series, mkt, dates, streak, cut99, splits, warnings = compute(rows, universe)
    anchors, strips = compute_anchors(universe, series, load_holders(), splits)
    stk = compute_stocks(load_stocks(), load_reports(),
                         asof=max((r["date"] for r in rows), default=None))

    force = compute_force(mkt, series, universe, load_float_mv())
    futpanel = compute_futures_panel(mkt, load_futures_holding())
    pcr = load_option_pcr()
    diverg = compute_divergence(mkt, futpanel, series, universe, pcr)
    aumattr = compute_aum_attribution(series, universe, mkt)
    page, inv, last_rows, win_flow = render(series, mkt, dates, streak, cut99,
                                            universe, anchors, strips, stk, splits, warnings,
                                            force, futpanel, diverg, aumattr)
    page = for_mobile(page)
    with open(os.path.join(BASE, "dashboard.html"), "w", encoding="utf-8") as f:
        f.write(page)
    write_csvs(series, mkt, inv, last_rows, stk, force, futpanel, diverg, aumattr)
    write_stock_csv(stk)
    xlsx = write_xlsx(series, mkt, inv, universe, stk)

    print("[OK] dashboard.html %d KB" % (os.path.getsize(os.path.join(BASE, "dashboard.html")) // 1024))
    print("[OK] %s" % xlsx)
    print("[OK] 一层窗口净申购 %+.1f 亿 / %d 日；底仓 %d（停用 %d）"
          % (win_flow, len([m for m in mkt if m["date"] >= WIN_START]), len(inv),
             sum(1 for a in inv if a["anchor"] == 0)))


if __name__ == "__main__":
    main()
