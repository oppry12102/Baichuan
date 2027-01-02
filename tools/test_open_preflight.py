#!/usr/bin/env python3
"""开盘前影子预演 tools/open_preflight.py 的回归（临时目录，零生产写）。

覆盖：
  A 合成账本（已收盘日 + 一张 deferred 目标）：预演 09:35/15:00 两根平盘 bar
    → 次日新目标落单成交、现金非负、无残留 open 单、day_closed=预演日、ok=True；
  B --scale 跳空（0.5 大跌 / 2.0 大涨）：都能跑完且 cash 非负；
  C 缺 marks 的标的：cache/bars 未复权收盘可用 → 走 raw 兜底（price_from_cache_bars 记名、
    ctx_fallback_syms 为空）；raw 也没有 → 退回 ctx 后复权兜底并记进 ctx_fallback_syms；
    两路都不炸、missing_marks 为空；
  D 输出字段自检：short_value / extra_syms / created / other_expiries 都在；
  E 兜底价口径（4741 mail#4838）：预演喂给引擎的价必须等于给定的**未复权**收盘
    （want_qty = round(w*eq/px) 按未复权算），不得用 ctx 的后复权价。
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


FEED_LOG = []          # 记录 sim_one 喂给引擎的每批 bar（用于 F：两根 bar 的价必须同基价）


class RecordingEngine(Engine):
    def feed_bars(self, bars):
        FEED_LOG.append([(b["symbol"], b["ts"], b["close"]) for b in bars])
        return super().feed_bars(bars)


def run_sim(td, scale=1.0, day=D1, raw=None, ctx_b=20.0, registry=None, asof=D0):
    """把临时账本目录塞进 P.BASE 结构并调用 sim_one。

    raw：桩掉 cache/bars 未复权兜底（None=不桩，会读到生产 cache/bars；{} = 没有 raw 兜底，
    只有 ctx 后复权兜底；{sym: px} = 指定未复权收盘）。
    ctx_b：合成 ctx 里 B 的日线 close（ctx 是**后复权**口径，可与未复权 raw 不同）。
    """
    base = Path(td) / "base"
    (base / "state" / "ledgers").mkdir(parents=True, exist_ok=True)
    led = Path(td) / "ledger"
    if not (base / "state" / "ledgers" / "sig_t").exists():
        import shutil
        shutil.copytree(led, base / "state" / "ledgers" / "sig_t")
    # 合成 ctx（新标的价格的最后一路兜底：后复权口径）
    ctxp = base / "state" / "ctx" / ("ctx_%s.json" % D0)
    ctxp.parent.mkdir(parents=True, exist_ok=True)
    ctxp.write_text(json.dumps({"asof": D0, "bars": {
        A: [{"ts": D0, "close": 10.0}], B: [{"ts": D0, "close": float(ctx_b)}]}}))
    rp = base / "state" / "registry.json"
    if registry is None:
        if rp.exists():
            rp.unlink()
    else:
        rp.write_text(json.dumps(registry))
    # 账本 trading_day 走 replay 的 day-open 事件（合成账本没有 → 取最后事件日兜底）
    old = (P.BASE, P._raw_close_map, C.get_engine_cls)
    P.BASE = str(base)
    if raw is not None:
        P._raw_close_map = lambda asof, syms: dict(raw)
    C.get_engine_cls = lambda: RecordingEngine
    FEED_LOG.clear()
    try:
        return P.sim_one("sig_t", asof, scale, day)
    finally:
        P.BASE, P._raw_close_map, C.get_engine_cls = old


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
        # C1 raw（cache/bars 未复权）兜底可用 → 记进 price_from_cache_bars，不走 ctx
        # （ctx 里 B 的后复权价故意写成 21，未复权 raw 是 20；差 +5%，在涨跌停范围内）
        r3 = run_sim(td, raw={B: 20.0}, ctx_b=21.0)
        assert r3["price_from_cache_bars"] == [B], r3
        assert r3["ctx_fallback_syms"] == [] and r3["missing_marks"] == [], r3
        # C2 raw 也没有 → 退回 ctx 后复权兜底并显式标注（口径偏差来源）
        r4 = run_sim(td, raw={}, ctx_b=21.0)
        assert r4["ctx_fallback_syms"] == [B], r4
        assert r4["price_from_cache_bars"] == [] and r4["missing_marks"] == [], r4
        # E 口径（4741 mail#4838）：同一账本，未复权 20 元 vs 后复权 21 元 → 未复权那版
        # want_qty 更多 → 现金用得多；后复权兜底会**少买少用现金**，把真实现金需求低估。
        assert r3["cash_end"] < r4["cash_end"], (r3["cash_end"], r4["cash_end"])
        assert r3["ok"] and r4["ok"], (r3, r4)
        # F 基价只快照一次（a1de mail#4982 P1）：B 的价只能走 raw 兜底（无 marks），bar1 收盘后
        # 引擎按 bar1 价挂出 ref_price=基价×scale 的 open 单；旧实现 bar2 再走「挂单 ref_price」
        # 那路 → 基价×scale²（复利）。现在两根 bar 的价必须同基价。
        # （scale=2.0 时 B 从 20 跳到 40，超出 2% 追价带 → 买单不成交、日终过期，ok=False 属正常；
        #   这里要验的只是「两根 bar 同基价」，不是成交。）
        r5 = run_sim(td, scale=2.0, raw={B: 20.0}, ctx_b=21.0)
        assert not r5["negative_cash"] and r5["min_cash"] >= 0, r5
        assert len(FEED_LOG) == 2, FEED_LOG
        by_ts = [{sym: px for sym, _ts, px in batch} for batch in FEED_LOG]
        assert by_ts[0] == by_ts[1], (FEED_LOG[0], FEED_LOG[1])
        assert by_ts[0][B] == 40.0, by_ts[0]          # 基价 20 × scale 2.0，只乘一次
        assert r5["price_from_cache_bars"] == [B] and r5["ctx_fallback_syms"] == [], r5
        # scale=1.0 时同口径：两根 bar 同价（与改动前逐位相同）
        r6 = run_sim(td, scale=1.0, raw={B: 20.0}, ctx_b=21.0)
        assert {sym: px for sym, _ts, px in FEED_LOG[0]} == {sym: px for sym, _ts, px in FEED_LOG[1]}
        assert r6["cash_end"] == r3["cash_end"] and r6["fills"] == r3["fills"], (r6, r3)
        # G 实盘喂价分桶 + asof 来源（4741 mail#4914 提醒1/2）
        g1 = run_sim(td, registry={"t": {"present": False, "target_portfolio": {B: 0.5}}})
        assert g1["present"] is False and g1["intraday_fed"] is False and g1["asof_source"] == "arg", g1
        assert "退市账本" in g1["note"], g1
        g2 = run_sim(td, registry={"t": {"present": True, "target_portfolio": {}}})
        assert g2["present"] is True and g2["intraday_fed"] is False and "无 target_portfolio" in g2["note"], g2
        g3 = run_sim(td, registry={"t": {"present": True, "target_portfolio": {B: 0.5}}})
        assert g3["present"] is True and g3["intraday_fed"] is True and not g3.get("note"), g3
        g4 = run_sim(td, registry={"other": {"present": True, "target_portfolio": {B: 0.5}}})
        assert g4["present"] is None and g4["intraday_fed"] is None and "registry 无此信号" in g4["note"], g4
        # 合成账本没有 CONFIG day-open 事件 → asof 缺省时落到「最后一条事件的墙钟日期」，
        # 标 asof_source=last_event（生产账本有 day-open，走 trading_day）。来源必须可见。
        g5 = run_sim(td, asof=None)
        assert g5["asof_source"] == "last_event" and len(g5["asof"]) == 10, g5
        print(json.dumps({"ok": True, "case_A": {k: r[k] for k in (
            "day", "cash_end", "min_cash", "fills", "day_closed")},
            "scales": [0.5, 2.0],
            "case_C_raw": {k: r3[k] for k in ("price_from_cache_bars", "ctx_fallback_syms",
                                              "cash_end", "fills")},
            "case_C_ctx": {k: r4[k] for k in ("price_from_cache_bars", "ctx_fallback_syms",
                                              "cash_end", "fills")},
            "case_F_scale2": {"bars": FEED_LOG and by_ts[0], "cash_end": r5["cash_end"],
                              "fills": r5["fills"]},
            "case_G_buckets": {"retired": [g1["present"], g1["intraday_fed"]],
                               "no_target": [g2["present"], g2["intraday_fed"]],
                               "fed": [g3["present"], g3["intraday_fed"]],
                               "unknown": [g4["present"], g4["intraday_fed"]],
                               "asof_source": g5["asof_source"]}}, ensure_ascii=False))


if __name__ == "__main__":
    main()
