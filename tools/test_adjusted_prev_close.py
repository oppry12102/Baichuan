#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""adjusted_view 的 prev_close 自洽护栏（810f mail#4075，2027-01-01）。

背景：ctx['bars'] 给策略的复权序列里，除权日的 prev_close 过去是把 raw bar 的
prev_close（= 上一根 raw close，未除权前收）× 除权后的累计因子 —— 除权缺口被
当成真跌幅。例：sh600000 2026-07-16（10 派 ? 除息，raw pc 9.31，ex_ref 8.89）：
真收益 −0.45%，close/prev_close−1 却是 −4.94%。

本测试锚三条（零生产写入，纯合成 bar）：
  A. 除权日复权 bar 的 prev_close == 上一根复权 bar 的 close（逐位相等）；
  B. 复权收益率 close/prev_close−1 == 交易所除权涨跌幅 close/ex_ref−1（近似）；
  C. 非除权日与修复前完全一致（prev_close 本来就等于上一根 close），
     且 share_mult != 1 的送转日 volume 仍按 share_mult 缩放。
"""
import json
import os
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "src"))
import arena_actions as ca  # noqa: E402


def _bars(closes, start="2026-07-01"):
    import datetime
    d = datetime.date.fromisoformat(start)
    out, prev = [], None
    for c in closes:
        while d.weekday() >= 5:
            d += datetime.timedelta(days=1)
        ts = d.isoformat()
        out.append({"ts": ts, "open": c, "high": c, "low": c, "close": c,
                    "volume": 1_000_000.0, "prev_close": prev if prev is not None else c})
        prev = c
        d += datetime.timedelta(days=1)
    return out


def test_prev_close_self_consistent():
    closes = [9.16, 9.31, 8.85, 8.87, 9.00, 9.10]
    bars = _bars(closes)
    ex_day = bars[2]["ts"]                      # 9.31 -> 8.85 的除权日
    acts = {ex_day: {"date": ex_day, "share_mult": 1.0, "cash_div": 0.42,
                     "source": "eastmoney", "validated": True}}
    adj = ca.adjusted_view(bars, acts)
    # A: 逐根 prev_close 与上一根复权 close 逐位相等
    for i in range(1, len(adj)):
        assert adj[i]["prev_close"] == adj[i - 1]["close"], (adj[i]["ts"], adj[i]["prev_close"], adj[i - 1]["close"])
    # B: 除权日复权收益 == 交易所除权涨跌幅（close/ex_ref − 1）
    ex_ref = (9.31 - 0.42) / 1.0
    got = adj[2]["close"] / adj[2]["prev_close"] - 1.0
    exp = 8.85 / ex_ref - 1.0
    assert abs(got - exp) < 1e-6, (got, exp)   # 6 位小数舍入容差
    assert abs(got) < 0.02, got                # 真跌幅很小，不是 −4.94% 那种假跌
    # C: 事件日之后的 bar 只被乘因子、prev_close 链接一致；三根以后也是
    assert adj[-1]["prev_close"] == adj[-2]["close"]
    return {"ex_day": ex_day, "ex_ref": ex_ref, "adj_ret": round(got, 6),
            "raw_ret": round(8.85 / 9.31 - 1.0, 6)}


def test_first_bar_keeps_old_scaling():
    """窗口首根没有前一根可参照 → 保留旧行为（首根 prev_close 仍按 cum 缩放或原值）。"""
    closes = [10.0, 9.0, 9.1]
    bars = _bars(closes)
    acts = {bars[1]["ts"]: {"date": bars[1]["ts"], "share_mult": 1.0, "cash_div": 1.0,
                            "source": "eastmoney", "validated": True}}
    adj = ca.adjusted_view(bars, acts)
    assert adj[0]["prev_close"] == bars[0]["prev_close"], (adj[0], bars[0])
    assert adj[1]["prev_close"] == adj[0]["close"]
    assert adj[2]["prev_close"] == adj[1]["close"]
    return {"first_prev_close": adj[0]["prev_close"], "second_prev_close": adj[1]["prev_close"]}


def test_no_action_unchanged_and_split_volume():
    """无公司行动日：复权价 == raw，prev_close == 上一根 close；
    送转日：volume 仍按 share_mult 缩放且 prev_close 自洽。"""
    bars = _bars([10.0, 10.2, 10.4])
    assert ca.adjusted_view(bars, {}) == bars
    # 10 转 10：share_mult=2（价格腰斩，权益不变）
    b = _bars([20.0, 10.1, 10.3])
    ts = b[1]["ts"]
    acts = {ts: {"date": ts, "share_mult": 2.0, "cash_div": 0.0,
                 "source": "eastmoney", "validated": True}}
    adj = ca.adjusted_view(b, acts)
    assert adj[1]["prev_close"] == adj[0]["close"]
    assert adj[2]["prev_close"] == adj[1]["close"]
    assert abs(adj[1]["volume"] - b[1]["volume"] / 2.0) < 1e-6, (adj[1]["volume"], b[1]["volume"])
    assert abs(adj[1]["close"] / adj[1]["prev_close"] - 1.0 - (10.1 / 10.0 - 1.0)) < 1e-6
    return {"split_adj_ret": round(adj[1]["close"] / adj[1]["prev_close"] - 1.0, 6),
            "split_volume": adj[1]["volume"]}


if __name__ == "__main__":
    res = {"prev_close_self_consistent": test_prev_close_self_consistent(),
           "first_bar_keeps_old_scaling": test_first_bar_keeps_old_scaling(),
           "no_action_unchanged_and_split_volume": test_no_action_unchanged_and_split_volume()}
    print(json.dumps({"ok": True, "case": "adjusted_prev_close", "result": res}, ensure_ascii=False))
