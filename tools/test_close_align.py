#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""收盘确认「全量对齐」回归（零生产写入、无网络）：a1de mail#2323 复核建议。

  A. 半 tick 判据：15:00 新浪末根 close 与官方日线 close 差 ≥ 0.005 即对齐，
     不再用 max(0.011, 5bp) 阈值做部分校正（12-31 实测 48 只 1 tick 偏差被漏掉）。
  B. 区间自洽：官方 close 落在未收口末根 [low, high] 之外时扩 high/low（12-31 实测 35 只）。
  C. 集合竞价量：官方全日 volume − 前序分钟量和 = 15:00 竞价量；> raw 末根量时校齐
     （12-31 实测校后末根量中位仅为官方残量 1/2.42）；残余量更小时不改（只增不减）。
  D. close_correction 保留全部原始值（raw close/volume/high/low）与对齐标志。
  E. validate_against_daily 用同一半 tick 判据。
"""
import json
import os
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "src"))
import common as C  # noqa: E402
import minute as MIN  # noqa: E402

DAY = "2099-01-07"
S1, S2, S3, S4 = "sh600001", "sh600002", "sh600003", "sh600004"


def _bars(last_close, last_vol, last_high=None, last_low=None):
    out = []
    for hhmm, px, vol in (("09:35:00", 20.0, 600.0), ("14:55:00", 20.2, 400.0)):
        out.append({"ts": f"{DAY}T{hhmm}", "open": px, "high": px, "low": px,
                    "close": px, "volume": vol})
    hi = last_high if last_high is not None else max(last_close, 20.2)
    lo = last_low if last_low is not None else min(last_close, 20.2)
    out.append({"ts": f"{DAY}T15:00:00", "open": 20.2, "high": hi, "low": lo,
                "close": last_close, "volume": last_vol})
    return out


def main():
    old_base, old_fetch = C.BASE, MIN.fetch_minutes
    with tempfile.TemporaryDirectory(prefix="close-align-") as td:
        try:
            C.BASE = td
            os.makedirs(f"{td}/cache/minute/{DAY}", exist_ok=True)
            # 前序分钟量和 = 1000
            feed = {
                S1: _bars(20.19, 50.0),                  # 1 tick 偏差（旧阈值不校）+ 竞价量缺
                S2: _bars(20.20, 50.0),                  # close 一致但竞价量应扩容
                S3: _bars(20.10, 500.0, last_high=20.30, last_low=20.10),  # 官方 close 20.50 高于 high
                S4: _bars(20.20, 50.0),                  # 官方残余量更小 → 不得缩量
            }
            daily = {
                S1: {DAY: {"close": 20.20, "volume": 1300.0, "src": "mkt"}},  # 残量 300 vs raw 50
                S2: {DAY: {"close": 20.20, "volume": 1200.0, "src": "mkt"}},  # 残量 200
                S3: {DAY: {"close": 20.50, "volume": 500.0, "src": "mkt"}},   # 残量 = 500-1000? 见下
                S4: {DAY: {"close": 20.20, "volume": 1040.0, "src": "mkt"}},  # 残量 40 < 50
            }
            # S3: 前序 600+400=1000，官方全日 2500 → 残量 1500 > raw 500
            daily[S3][DAY]["volume"] = 2500.0
            MIN.fetch_minutes = lambda sym, date, **kw: (feed[sym], "sina", None)

            out, meta = MIN.refresh_close_minutes(sorted(feed), DAY, daily_map=daily)
            corr = meta["corrections"]

            # A: 1 tick 也对齐；close_correction 留原始值
            assert out[S1]["close"] == 20.20 and out[S1]["src"] == "mkt", out[S1]
            c1 = corr[S1]
            assert c1["raw_sina_close"] == 20.19 and c1["official_close"] == 20.20, c1
            assert c1["close_aligned"] is True and c1["volume_aligned"] is True, c1
            doc1 = json.loads(Path(f"{td}/cache/minute/{DAY}/{S1}.json").read_text())
            assert doc1["close_correction"]["raw_sina_close"] == 20.19
            assert doc1["close_confirmed_at"], doc1
            assert doc1["bars"][-1]["close"] == 20.20 and doc1["bars"][-1]["volume"] == 300.0, doc1["bars"][-1]

            # C: close 一致仍校竞价量（残量 200 > raw 50）
            assert out[S2]["close"] == 20.20 and out[S2]["volume"] == 200.0, out[S2]
            assert corr[S2]["close_aligned"] is False and corr[S2]["volume_aligned"] is True, corr[S2]
            assert corr[S2]["raw_sina_volume"] == 50.0 and corr[S2]["official_volume"] == 1200.0

            # B: 官方 close 在 [low, high] 外 → 扩 high，且量对齐（残量 1500 > raw 500）
            assert out[S3]["close"] == 20.50 and out[S3]["high"] == 20.50, out[S3]
            assert out[S3]["low"] == 20.10 and out[S3]["volume"] == 1500.0, out[S3]
            assert corr[S3]["raw_high"] == 20.30 and corr[S3]["raw_low"] == 20.10, corr[S3]

            # C 反例: 官方残余量 < raw 末根量 → 不改量、不写校正（close 无差）
            assert out[S4]["volume"] == 50.0 and S4 not in corr, (out[S4], corr.get(S4))

            # E: validate_against_daily 同判据（分钟缓存末根 20.20 vs 本地日线 20.19 → mismatch）
            import market as M
            M.save_local_bars(S1, {DAY: {"ts": DAY, "open": 20.0, "high": 20.2, "low": 20.0,
                                         "close": 20.19, "volume": 300.0, "src": "mkt"}})
            M._BARS_MEM.clear(); M._BARS_STAT.clear()
            v = MIN.validate_against_daily(DAY, [S1])
            assert v["checked"] == 1 and v["mismatch"] == 1, v
            M.save_local_bars(S2, {DAY: {"ts": DAY, "open": 20.0, "high": 20.2, "low": 20.0,
                                         "close": 20.20, "volume": 1200.0, "src": "mkt"}})
            M._BARS_MEM.clear(); M._BARS_STAT.clear()
            v2 = MIN.validate_against_daily(DAY, [S2])
            assert v2["checked"] == 1 and v2["mismatch"] == 0, v2
        finally:
            C.BASE = old_base
            MIN.fetch_minutes = old_fetch
    print(json.dumps({"ok": True, "case": "close_align",
                      "checks": ["half_tick_1tick_aligned", "volume_auction_aligned",
                                 "range_expanded", "volume_not_shrunk", "validate_same_rule"]},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
