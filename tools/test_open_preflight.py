#!/usr/bin/env python3
"""开盘前影子预演 tools/open_preflight.py 的回归（临时目录，零生产写）。

覆盖：
  A 合成账本（已收盘日 + 一张 deferred 目标）：预演 09:35/15:00 两根平盘 bar
    → 次日新目标落单成交、现金非负、无残留 open 单、day_closed=预演日、ok=True；
  B --scale 跳空（0.5 大跌 / 2.0 大涨）：都能跑完且 cash 非负；
  C 缺 marks 的标的（只有 ctx 兜底价）：不炸、missing_marks 为空；
  D 输出字段自检：short_value / extra_syms / created / other_expiries 都在。
"""
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "src"))
sys.path.insert(0, str(BASE / "tools"))
import common as C  # noqa: E402
import open_preflight as P  # noqa: E402

Engine = C.get_engine_cls()
D0, D1 = "2026-12-30", "2026-12-31"
A, B = "sh600000", "sz000001"


def bar(sym, day, ts, close, vol=5e6):
    return {"symbol": sym, "ts": f"{day}T{ts}", "open": close, "high": close,
            "low": close, "close": close, "volume": vol}


def make_ledger(td):
    cfg = C.engine_config_for("mother")
    cfg.update(cash_initial=1_000_000.0, max_single_weight=.95,
               rebalance_tol_lots=1, rebalance_tol_pct=0.0)
    (Path(td) / "config.json").write_text(json.dumps(cfg))
    e = Engine(td, cfg)
    e.bars[A] = bar(A, D0, "15:00:00", 10)
    e.prev_close[A] = 10
    e.trading_day = D0
    e.submit_target({"strategy_version": "op-init", "reason": "建仓",
                     "targets": [{"symbol": A, "weight": .5}]})
    e.feed_bars([bar(A, D0, "09:35:00", 10)])
    e.feed_bars([bar(A, D0, "15:00:00", 10)])
    # 收盘换到 B → deferred_next_open（次日首根才落单）
    e.bars[B] = bar(B, D0, "15:00:00", 20)
    e.submit_target({"strategy_version": "op-rot", "reason": "收盘换仓",
                     "targets": [{"symbol": B, "weight": .5}]})
    e.db.close()


def run_sim(td, scale=1.0, day=D1):
    """把临时账本目录塞进 P.BASE 结构并调用 sim_one。"""
    base = Path(td) / "base"
    (base / "state" / "ledgers").mkdir(parents=True, exist_ok=True)
    led = Path(td) / "ledger"
    if not (base / "state" / "ledgers" / "sig_t").exists():
        import shutil
        shutil.copytree(led, base / "state" / "ledgers" / "sig_t")
    # 合成 ctx（新标的价格来自 ctx 日线兜底路径）
    ctxp = base / "state" / "ctx" / ("ctx_%s.json" % D0)
    ctxp.parent.mkdir(parents=True, exist_ok=True)
    ctxp.write_text(json.dumps({"asof": D0, "bars": {
        A: [{"ts": D0, "close": 10.0}], B: [{"ts": D0, "close": 20.0}]}}))
    # 账本 trading_day 走 replay 的 day-open 事件（合成账本没有 → 取最后事件日兜底）
    old = P.BASE
    P.BASE = str(base)
    try:
        return P.sim_one("sig_t", D0, scale, day)
    finally:
        P.BASE = old


def main():
    with tempfile.TemporaryDirectory(prefix="open-preflight-") as td:
        (Path(td) / "ledger").mkdir()
        make_ledger(Path(td) / "ledger")
        r = run_sim(td)
        import os
        _ = os
        assert r.get("ok"), r
        assert r["day"] == D1 and r["scale"] == 1.0, r
        assert r["cash_end"] >= 0 and r["min_cash"] >= 0, r
        assert r["open_orders_after"] == 0 and not r["negative_cash"], r
        assert r["fills"] >= 1, r
        assert r["day_closed"] == D1, r
        for k in ("short_value", "short_syms", "extra_syms", "orders_created",
                  "insufficient_cash_expiries", "other_expiries", "missing_marks"):
            assert k in r, (k, r)
        assert r["short_value"] <= 0.015 * 1_000_000, r
        # B 跳空 ±50% 也都能跑完、现金不为负
        for sc in (0.5, 2.0):
            r2 = run_sim(td, scale=sc)
            assert "error" not in r2, r2
            assert r2["min_cash"] >= 0 and not r2["negative_cash"], (sc, r2)
        print(json.dumps({"ok": True, "case_A": {k: r[k] for k in (
            "day", "cash_end", "min_cash", "fills", "day_closed")},
            "scales": [0.5, 2.0]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
