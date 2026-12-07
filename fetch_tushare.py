# -*- coding: utf-8 -*-
"""
Tushare 取数适配层：把真实行情/份额写成 data/ 下的标准 CSV，供 build.py 直接消费。

只用标准库（urllib + json + csv），不需要 pip install tushare。

token 读取顺序：
  1. 命令行 --token
  2. 环境变量 TUSHARE_TOKEN
  3. data/tushare_token.txt（一行纯文本）

用法：
  python fetch_tushare.py --start 20260101 --end 20261126
  python fetch_tushare.py --check                 # 只验证 token 与权限，不落盘
  python fetch_tushare.py --mock                  # 用内置样例跑通全链路（自测用）

已知缺口（Tushare 无对应日频字段，留空 -> build.py 自动降级并告警）：
  tail_ret / tail_share   需要 ETF 分钟线
  premium_pct             需要盘中 IOPV，这里用收盘 (close-nav)/nav 近似
  basis_chg / skew_chg    需要期指/期权日线，单独开关
"""
import argparse
import csv
import json
import os
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402

API = "http://api.tushare.pro"
BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
PAGE = 5000


# ------------------------------------------------------------------ 传输层
class TS:
    def __init__(self, token, mock=False):
        self.token = token
        self.mock = mock
        self.calls = 0

    def call(self, api_name, fields="", **params):
        self.calls += 1
        if self.mock:
            return MOCK.get(api_name, {"fields": [], "items": []})
        body = json.dumps({"api_name": api_name, "token": self.token,
                           "params": params, "fields": fields}).encode("utf-8")
        for attempt in range(4):
            try:
                req = urllib.request.Request(
                    API, data=body, headers={"Content-Type": "application/json"})
                raw = urllib.request.urlopen(req, timeout=30).read()
                js = json.loads(raw.decode("utf-8"))
                if js.get("code") != 0:
                    raise RuntimeError(f"{api_name}: {js.get('msg')} (code={js.get('code')})")
                d = js.get("data") or {"fields": [], "items": []}
                return {"fields": d.get("fields", []), "items": d.get("items", [])}
            except (urllib.error.URLError, TimeoutError) as e:
                if attempt == 3:
                    raise
                time.sleep(1.5 * (attempt + 1))
            except RuntimeError:
                raise

    @staticmethod
    def rows(resp):
        f = resp["fields"]
        return [dict(zip(f, it)) for it in resp["items"]]


# ------------------------------------------------------------------ 标的池
def load_universe():
    p = os.path.join(DATA, "etf_universe.csv")
    out = []
    with open(p, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            if r.get("code"):
                out.append({"code": r["code"].strip(), "name": r["name"].strip(),
                            "tier": int(r["tier"]), "future": (r.get("future") or "").strip()})
    return out


BENCH = {  # 指数代码 -> 用于哪组 ETF
    "000300.SH": "沪深300",
    "000016.SH": "上证50",
    "000905.SH": "中证500",
    "000852.SH": "中证1000",
    "399006.SZ": "创业板",
    "000688.SH": "科创50",
    "000510.SH": "中证A500",
}
FUT_MAIN = {"IF": "IF.CFX", "IH": "IH.CFX", "IC": "IC.CFX", "IM": "IM.CFX"}


# ------------------------------------------------------------------ 抓取
def fetch_daily(ts, codes, start, end):
    """fund_daily -> {code: {date: {close, amount, low, pre_close}}}"""
    out = {}
    for code in codes:
        ts_code = code + (".SH" if code[0] in "56" else ".SZ")
        r = ts.call("fund_daily", ts_code=ts_code, start_date=start, end_date=end)
        for x in ts.rows(r):
            out.setdefault(code, {})[str(x["trade_date"])] = x
    return out


def fetch_nav(ts, codes, start, end):
    """fund_nav -> {code: {date: unit_nav}}"""
    out = {}
    for code in codes:
        ts_code = code + (".SH" if code[0] in "56" else ".SZ")
        r = ts.call("fund_nav", ts_code=ts_code, start_date=start, end_date=end)
        for x in ts.rows(r):
            v = x.get("unit_nav") or x.get("accum_nav")
            if v:
                out.setdefault(code, {})[str(x["nav_date"])] = float(v)
    return out


def fetch_share(ts, codes, start, end):
    """fund_share -> {code: {date: 亿份}}；fd_share 单位是万份"""
    out = {}
    for code in codes:
        ts_code = code + (".SH" if code[0] in "56" else ".SZ")
        r = ts.call("fund_share", ts_code=ts_code, start_date=start, end_date=end)
        for x in ts.rows(r):
            v = x.get("fd_share")
            if v is not None:
                out.setdefault(code, {})[str(x["trade_date"])] = float(v) / 10000.0
    return out


def fetch_index(ts, start, end):
    """{code: {date: {"pct":…, "close":…}}}，close 给基差算现货用"""
    out = {}
    for code in BENCH:
        r = ts.call("index_daily", ts_code=code, start_date=start, end_date=end)
        for x in ts.rows(r):
            out.setdefault(code, {})[str(x["trade_date"])] = {
                "pct": float(x["pct_chg"]), "close": float(x["close"])}
    return out


SPOT = {"IF": "000300.SH", "IH": "000016.SH", "IC": "000905.SH", "IM": "000852.SH"}


def fetch_futures(ts, start, end, idx):
    """按产品返回 {product: {date: (contract, annualized_basis)}}。

    每天挑持仓量最大的未到期合约（自动换月），年化基差 = 基差率 × 365 / 剩余天数。
    """
    r = ts.call("fut_basic", exchange="CFFEX", fut_type="1",
                fields="ts_code,symbol,list_date,delist_date")
    con = []
    for x in ts.rows(r):
        sym = str(x.get("symbol") or "")
        prod = sym[:2]
        if prod not in SPOT:
            continue
        ld, dd = str(x.get("list_date") or ""), str(x.get("delist_date") or "")
        if not dd or dd < start or (ld and ld > end):
            continue
        con.append({"ts_code": x["ts_code"], "prod": prod, "delist": dd})

    daily = {}
    for c in con:
        try:
            rr = ts.call("fut_daily", ts_code=c["ts_code"],
                         start_date=max(start, c.get("list_date") or start), end_date=end)
        except RuntimeError:
            continue
        for x in ts.rows(rr):
            d = str(x["trade_date"])
            if not (start <= d <= end):
                continue
            daily.setdefault(c["prod"], {}).setdefault(d, []).append(
                (float(x.get("oi") or 0), c["ts_code"], float(x["close"]), c["delist"]))

    out = {}
    for prod, byd in daily.items():
        for d, lst in byd.items():
            oi, code, close, delist = max(lst)
            spot = (idx.get(SPOT[prod], {}) or {}).get(d)
            if not spot or not spot.get("close"):
                continue
            days = (time.mktime(time.strptime(delist, "%Y%m%d"))
                    - time.mktime(time.strptime(d, "%Y%m%d"))) / 86400.0
            if days < 5:      # 临近到期时年化会爆炸，直接跳过
                continue
            rate = (close - spot["close"]) / spot["close"] * 100
            out.setdefault(prod, {})[d] = (code, rate * 365.0 / days)
    return out


# ------------------------------------------------------------------ 组装

def _basis_chg(fut, prod, d, prevb):
    """年化基差率的日差；换月日返回空（不同合约的基差不可比）。"""
    if prod not in fut or d not in fut[prod]:
        return ""
    con, ann = fut[prod][d]
    if not prevb or prevb[0] != con:
        return ""
    return round(ann - prevb[1], 4)


def _basis_level(fut, prod, d):
    """年化基差水平（%），与 basis_chg 配套，用来区分"升水收窄"还是"贴水加深"。"""
    if prod not in fut or d not in fut[prod]:
        return ""
    return round(fut[prod][d][1], 4)


def build_rows(uni, daily, navs, shares, idx, fut):
    rows = []
    for u in uni:
        code = u["code"]
        dts = sorted(set(daily.get(code, {})) & set(navs.get(code, {})) & set(shares.get(code, {})))
        bench = bench_of(u)
        prev_close = None
        prod = (u.get("future") or "").strip()
        prevb = None
        for d in dts:
            q = daily[code][d]
            nav = navs[code][d]
            sh = shares[code][d]
            close = float(q["close"])
            pre = float(q.get("pre_close") or prev_close or close)
            low = float(q.get("low") or close)
            px = (close / pre - 1) * 100 if pre else 0.0
            low_pct = (low / pre - 1) * 100 if pre else 0.0
            rows.append({
                "date": f"{d[:4]}-{d[4:6]}-{d[6:]}", "code": code, "name": u["name"],
                "shares_yi": round(sh, 4), "nav": round(nav, 4), "close": round(close, 4),
                "amount_yi": round(float(q.get("amount") or 0) / 1e5, 4),   # 千元 -> 亿元
                "index_pct": round((idx.get(bench, {}).get(d) or {}).get("pct", 0.0), 4),
                "low_pct": round(low_pct, 4),
                "premium_pct": round((close - nav) / nav * 100, 4) if nav else 0.0,
                "tail_share": "", "tail_ret": "",
                "basis_chg": _basis_chg(fut, prod, d, prevb),
                "basis_ann": _basis_level(fut, prod, d),
                "skew_chg": "",
            })
            prev_close = close
            if prod in fut and d in fut[prod]:
                prevb = fut[prod][d]
    return rows


def bench_of(u):
    n = u["name"]
    for k, v in (("沪深300", "000300.SH"), ("上证50", "000016.SH"),
                 ("中证500", "000905.SH"), ("中证1000", "000852.SH"),
                 ("创业板", "399006.SZ"), ("科创50", "000688.SH"), ("A500", "000510.SH")):
        if k in n:
            return v
    return "000300.SH"


FIELDS = ["date", "code", "name", "shares_yi", "nav", "close", "amount_yi",
          "index_pct", "low_pct", "premium_pct", "tail_share", "tail_ret",
          "basis_chg", "basis_ann", "skew_chg"]


def write_csv(rows, path):
    """合并写入：新抓的字段覆盖，其余列（尾盘/偏度）保留历史"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    added, kept, total = store.merge(path, rows)
    print(f"[*] 合并：新增 {added} 行 / 更新 {kept} 行 / 合计 {total} 行")


# ------------------------------------------------------------------ mock
def _mk_mock():
    """最小可用样例：全池 × 20 天，用于验证链路而不是验证数值。"""
    import random
    rnd = random.Random(20261201)
    codes = [u["code"] for u in load_universe()] if os.path.exists(
        os.path.join(DATA, "etf_universe.csv")) else ["510300"]
    dates = []
    d0 = time.mktime(time.strptime("20260803", "%Y%m%d"))
    while len(dates) < 80:
        d0 += 86400
        t = time.localtime(d0)
        if t.tm_wday < 5:
            dates.append(time.strftime("%Y%m%d", t))
    daily, nav, shr, idx = {}, {}, {}, {}
    for i, c in enumerate(codes):
        px = 1.0 + i * 0.2
        sh = 100 + i * 40
        for d in dates:
            px *= 1 + rnd.gauss(0.0005, 0.012)
            sh += rnd.gauss(2.0, 6.0)
            daily.setdefault(c, {})[d] = {"close": px, "pre_close": px / (1 + rnd.gauss(0, 0.01)),
                                          "low": px * 0.99, "amount": rnd.uniform(5e5, 3e6)}
            nav.setdefault(c, {})[d] = px * 0.9995
            shr.setdefault(c, {})[d] = sh
    for b in BENCH:
        idx[b] = {d: {"pct": round(rnd.gauss(0.05, 1.1), 3), "close": 4000.0 + rnd.gauss(0, 50)}
                  for d in dates}
    m = {}
    inp = {"fund_daily": daily, "fund_nav": nav, "fund_share": shr, "index_daily": idx}
    for api, per_code in inp.items():
        fields = {"fund_daily": ["ts_code", "trade_date", "close", "pre_close", "low", "amount"],
                  "fund_nav": ["ts_code", "nav_date", "unit_nav"],
                  "fund_share": ["ts_code", "trade_date", "fd_share"],
                  "index_daily": ["ts_code", "trade_date", "pct_chg", "close"]}[api]
        items = []
        for code, ds in per_code.items():
            for d, v in ds.items():
                if api == "fund_daily":
                    items.append([code, d, v["close"], v["pre_close"], v["low"], v["amount"]])
                elif api == "fund_nav":
                    items.append([code, d, v])
                elif api == "fund_share":
                    items.append([code, d, v * 10000])
                else:
                    items.append([code, d, v["pct"], 4000.0])
        m[api] = {"fields": fields, "items": items}
    m["fut_daily"] = {"fields": [], "items": []}
    m["fut_basic"] = {"fields": [], "items": []}
    return m


MOCK = {}


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--token", default="")
    ap.add_argument("--start", default="20260101")
    ap.add_argument("--end", default=time.strftime("%Y%m%d"))
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--mock", action="store_true")
    ap.add_argument("--out", default=os.path.join(DATA, "etf_daily.csv"))
    a = ap.parse_args()

    global MOCK
    if a.mock:
        MOCK = _mk_mock()
        token = "mock"
    else:
        token = a.token or os.environ.get("TUSHARE_TOKEN", "")
        if not token:
            tp = os.path.join(DATA, "tushare_token.txt")
            if os.path.exists(tp):
                # utf-8-sig：记事本存的 BOM 会让 token 前面多一个不可见字符
                token = open(tp, encoding="utf-8-sig").read().strip()
        if token and len(token) < 20:
            print(f"[!] token 只有 {len(token)} 个字符，正常是 40 位左右，检查是否复制完整")
        if not token:
            print("[X] 没有 token：用 --token、环境变量 TUSHARE_TOKEN，或写 data/tushare_token.txt")
            print("    先在 https://tushare.pro/user/token 取，再跑 --check 验证权限")
            return 2

    ts = TS(token, mock=a.mock)
    uni = load_universe()
    codes = [u["code"] for u in uni]
    print(f"[*] 标的 {len(codes)} 只，区间 {a.start} ~ {a.end}")

    try:
        daily = fetch_daily(ts, codes, a.start, a.end)
        navs = fetch_nav(ts, codes, a.start, a.end)
        shares = fetch_share(ts, codes, a.start, a.end)
        idx = fetch_index(ts, a.start, a.end)
        fut = fetch_futures(ts, a.start, a.end, idx)
    except RuntimeError as e:
        print("[X] 接口报错：", e)
        print("    常见原因：token 无效 / 该接口积分不足 / 当日调用超限")
        return 3

    rows = build_rows(uni, daily, navs, shares, idx, fut)
    print(f"[*] 组装 {len(rows)} 行，API 调用 {ts.calls} 次")
    miss = [c for c in codes if not shares.get(c)]
    if miss:
        print(f"[!] 这些标的拿不到份额：{miss}")
    if a.check:
        print("[ok] token 与基础权限可用")
        return 0
    write_csv(rows, a.out)
    m = store.manifest(a.out)
    print(f"[i] 覆盖：{m['codes']} 只 × {m['dates']} 日 = {m['rows']} 行")
    print(f"[OK] {a.out}")
    print("[i] 尾盘/偏度由 fetch_tail / fetch_skew 负责，本次不覆盖已有值")
    return 0


if __name__ == "__main__":
    sys.exit(main())
