# -*- coding: utf-8 -*-
"""
一键增量更新：拉数据 → 合并入库 → 重建看板。

  第一次： python update_all.py --full
  日常：   python update_all.py          # 只补最近 15 天，历史不动

三条数据线各写各的列，靠 store 合并，先跑哪个都不影响结果：
  fetch_tushare  份额/净值/行情/基差
  fetch_skew     偏度（期权 IV）
  fetch_tail     尾盘（东财 5 分钟线，只能回看 32 天，所以每天都得跑）
"""
import argparse
import datetime as dt
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
ETF = os.path.join(HERE, "data", "etf_daily.csv")


def run(script, *args):
    cmd = [PY, os.path.join(HERE, script)] + list(args)
    print(f"\n=== {script} {' '.join(args)} ===", flush=True)
    r = subprocess.run(cmd, cwd=HERE)
    if r.returncode != 0:
        print(f"[!] {script} 失败，退出码 {r.returncode}")
        return False
    return True


def last_date():
    sys.path.insert(0, HERE)
    import store
    rows = store.read(ETF)
    ds = [r["date"] for r in rows if r.get("date")]
    return max(ds) if ds else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--full", action="store_true", help="从头拉全部历史")
    ap.add_argument("--days", type=int, default=15, help="增量窗口（自然日）")
    ap.add_argument("--skip-build", action="store_true")
    a = ap.parse_args()

    today = dt.date.today().strftime("%Y%m%d")
    if a.full or not last_date():
        start = "20200101"
        print("[*] 全量模式：从 2020-01-01 开始")
    else:
        d = dt.datetime.strptime(last_date(), "%Y-%m-%d").date()
        start = (d - dt.timedelta(days=a.days)).strftime("%Y%m%d")
        print(f"[*] 增量模式：库内最新 {last_date()}，回溯 {a.days} 天 → {start}")

    if not run("fetch_tushare.py", "--start", start, "--end", today):
        return 1
    if not run("fetch_float_mv.py", "--start", start, "--end", today):
        print("[!] float_mv 失败，力度面板沿用旧值")
    # 期货席位：优先走 tushare API 增量（仅标准库）；首次初始化才需要 pandas
    if not run("fetch_futures_holding.py", "--start", start, "--end", today):
        print("[!] futures_holding 失败，席位卡沿用旧值")
    if not run("fetch_skew.py", "--start", start, "--end", today, "--write"):
        print("[!] skew 失败，不影响其余列")
    if not run("fetch_option_oi.py", "--start", start, "--end", today):
        print("[!] option_oi 失败，证据组合卡沿用旧值")
    if not run("fetch_tail.py", "--write"):
        print("[!] tail 失败，不影响其余列")
    if not a.skip_build and not run("build.py"):
        return 1

    import store
    m = store.manifest(ETF)
    print("\n=== 数据现状 ===")
    print(f"  {m['codes']} 只 × {m['dates']} 日 = {m['rows']} 行")
    for f in ("shares_yi", "basis_chg", "skew_chg", "tail_share", "tail_ret"):
        b = m["fields"].get(f)
        if b:
            print(f"  {f:12s} {b['n']:5d} 行  {b['from']} ~ {b['to']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
