# -*- coding: utf-8 -*-
"""
增量存储：所有取数脚本都通过这里落盘，规则是"只增不减"。

- merge：新数据按 (date, code) 合并；新值为空时保留旧值（避免把尾盘/偏度覆盖掉）
- patch：只更新指定字段（skew / tail 这类单列回填）
- manifest：记录各字段覆盖区间与最近更新，方便判断数据新鲜度

三个取数脚本各自只写自己负责的列，先后顺序无关紧要：
  fetch_tushare → 份额/净值/行情/基差
  fetch_skew    → 偏度
  fetch_tail    → 尾盘
"""
import csv
import datetime as dt
import json
import os

FIELDS = ["date", "code", "name", "shares_yi", "nav", "close", "amount_yi",
          "index_pct", "low_pct", "premium_pct", "tail_share", "tail_ret",
          "basis_chg", "basis_ann", "skew_chg"]
KEY = ("date", "code")


def read(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8-sig") as f:
        return [dict(r) for r in csv.DictReader(f)]


def write(path, rows):
    rows.sort(key=lambda r: (r[KEY[0]], r[KEY[1]]))
    tmp = path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in FIELDS})
    os.replace(tmp, path)


def _blank(v):
    return v is None or str(v).strip() == ""


def merge(path, new_rows):
    """新行合并进旧表：空值不覆盖旧值，旧日期不会被删"""
    old = read(path)
    idx = {tuple(r[k] for k in KEY): r for r in old}
    added = kept = 0
    for nr in new_rows:
        k = tuple(nr[kk] for kk in KEY)
        cur = idx.get(k)
        if cur is None:
            idx[k] = {f: nr.get(f, "") for f in FIELDS}
            added += 1
        else:
            for f in FIELDS:
                v = nr.get(f, "")
                if f in KEY or not _blank(v):
                    cur[f] = v
            kept += 1
    write(path, list(idx.values()))
    return added, kept, len(idx)


def patch(path, updates):
    """updates: {(date, code): {field: value}}，只改给定字段"""
    rows = read(path)
    idx = {tuple(r[k] for k in KEY): r for r in rows}
    n = 0
    for k, fv in updates.items():
        r = idx.get(k)
        if r is None:
            continue
        r.update(fv)
        n += 1
    write(path, rows)
    return n


def manifest(path, extra=None):
    rows = read(path)
    by = {}
    for r in rows:
        d = r.get("date", "")
        if not d:
            continue
        for f in FIELDS[3:]:
            v = r.get(f, "")
            if str(v).strip() in ("", "None"):
                continue
            b = by.setdefault(f, {"n": 0, "from": d, "to": d})
            b["n"] += 1
            b["from"] = min(b["from"], d)
            b["to"] = max(b["to"], d)
    out = {"rows": len(rows), "dates": len({r.get("date") for r in rows}),
           "codes": len({r.get("code") for r in rows}),
           "fields": by, "updated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    if extra:
        out.update(extra)
    p = os.path.join(os.path.dirname(path), "_manifest.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    return out
