# quant

市场资金监测看板，单文件静态页：**https://essay.alphta.com/quant/**

## 它怎么更新

- **云端**：`.github/workflows/daily.yml` 每个交易日 15:35 / 17:35（北京时间）自动跑
  `update_all.py`（取数）→ `build.py`（重建看板）→ `cp dashboard.html index.html` →
  `git commit --amend` + `git push -f`。
- **本地兜底**：Mac 上的 `auto_refresh.py`（launchd 18:30）走同一条链路；
  发布前先看远端数据日期，云端已经更新过就自动跳过，不会互相覆盖。

## 为什么仓库永远只有一个提交

每次更新都用 `--amend` 覆盖同一个提交再 force push，所以 `git log` 永远只有 1 条，
仓库体积恒定（约 1–2 MB），不会因为每天更新而膨胀。

## 数据

`data/` 下是增量维护的行情数据（ETF 份额/净值/基差、期权 PCR/偏度、期货持仓、尾盘资金）。
tushare token 不入库：云端从 repository secret `TUSHARE_TOKEN` 写入，本地读
`data/tushare_token.txt`（已 gitignore）。

## 常用命令

```bash
python update_all.py     # 增量取数
python build.py          # 重建看板（dashboard.html）
```
