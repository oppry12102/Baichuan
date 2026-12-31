#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""a1de mail#2002 三处残差 + 提示4 的隔离回归（全部临时目录，零生产写入、无网络）。

  残差1 build_board：mother.equity 与 nav/excess 同一基数（已结算 asof 取 curve 末行），
         实时引擎估值另列 equity_live/equity_live_diff/nav_live。
  残差2 prime_confirmed_close_marks：已收盘日「持仓但不在最新目标」的旧仓，仅在当日分钟缓存
         带 close_confirmed_at 时把 mark 校到官方 close；未确认历史日（如 12-31）不动。
  残差3 same_value_source_change：mkt↔d093 同值换源不进 journal/last_events，只计 batch；
         数值确有差异仍是 source_change 并写 journal。
  提示4 cancel_retired_signal_orders：present=false 账本的残留 open 单以 reason=signal_retired
         清退（活跃账本不受影响）。
"""
import json
import os
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "src"))
import common as C  # noqa: E402
import core as K  # noqa: E402
import market as M  # noqa: E402

Engine = C.get_engine_cls()
DAY, PREV, SYM = "2099-01-06", "2099-01-05", "sh600002"
OTHER = "sh600003"


def bar(sym, d, ts, close, vol=5e6):
    return {"symbol": sym, "ts": f"{d}T{ts}", "open": close, "high": close,
            "low": close, "close": close, "volume": vol}


class _StubEngine:
    def __init__(self, eq, cash, pos):
        self._eq, self.cash, self.pos, self.orders = eq, cash, pos, {}

    def equity(self):
        return self._eq

    def last_price(self, s):
        return self.pos[s]["px"]

    def position_weight(self, s):
        return self.pos[s]["qty"] * self.pos[s]["px"] / self._eq


def case_residual1():
    """build_board: equity 与 nav 同一基数（curve 末行），live 另列。"""
    cfg = C.load_config()
    cash_init = 1_000_000.0
    curve_eq = 1_004_000.0
    live_eq = 1_002_000.0
    perf = {"perf": {}, "mother_rows": [{"date": DAY, "equity": curve_eq,
                                         "fills": 3, "pos_w": 0.5,
                                         "bench_ret": 0.001}]}
    stub = _StubEngine(live_eq, 500_000.0, {SYM: {"qty": 100, "px": 20.0}})
    K._ENG_CACHE["mother:mother"] = stub
    try:
        cfg2 = json.loads(json.dumps(cfg))
        cfg2["mother"]["cash_initial"] = cash_init
        board = K.build_board(DAY, cfg2, {}, perf, {}, {}, {}, {SYM: 0.012}, [PREV, DAY],
                              {PREV: 3000.0, DAY: 3010.0}, {}, "test", (True, "tgt-x"))
    finally:
        K._ENG_CACHE.pop("mother:mother", None)
    m = board["mother"]
    assert abs(m["equity"] - curve_eq) < 1e-6 and m["equity_basis"] == "mother_curve", m
    assert abs(m["nav"] - curve_eq / cash_init) < 1e-6
    assert m["equity_live"] == live_eq and m["equity_live_diff"] == -2000.0, m
    assert abs(m["nav_live"] - live_eq / cash_init) < 1e-6
    assert abs(m["ret_pct"] - round((curve_eq / cash_init - 1.0) * 100, 4)) < 1e-9
    return {"equity": m["equity"], "nav": m["nav"], "equity_live": m["equity_live"],
            "equity_live_diff": m["equity_live_diff"], "equity_basis": m["equity_basis"]}


def case_residual2():
    """prime_confirmed_close_marks：仅已确认分钟缓存的旧仓 mark 校到官方 close。"""
    with tempfile.TemporaryDirectory(prefix="residual2-") as td:
        old = (K.STATE_DIR, K.LEDGERS_DIR, K.REGISTRY_P, K.INTRADAY_STATUS_P, C.BASE)
        cache = dict(K._ENG_CACHE)
        try:
            C.BASE = td
            K.STATE_DIR = td + "/state"
            K.LEDGERS_DIR = K.STATE_DIR + "/ledgers"
            K.REGISTRY_P = K.STATE_DIR + "/registry.json"
            K.INTRADAY_STATUS_P = K.STATE_DIR + "/intraday_status.json"
            os.makedirs(K.LEDGERS_DIR)
            K._ENG_CACHE.clear()
            C.atomic_write_json(K.REGISTRY_P, {})
            cfg = C.load_config()
            cfg["mother"]["cash_initial"] = 1_000_000.0
            e = K.get_engine("mother", "mother", cfg)
            e.bars = {SYM: bar(SYM, DAY, "15:00:00", 10.10), OTHER: bar(OTHER, DAY, "15:00:00", 20.20)}
            e.marks = {SYM: 10.10, OTHER: 20.20}
            e.pos = {SYM: {"qty": 1000, "avail": 0, "last_price": 10.10},
                     OTHER: {"qty": 500, "avail": 0, "last_price": 20.20}}
            e.trading_day = DAY
            e._day_closed = DAY
            # 官方日线：SYM 10.00（与分钟价差 0.10）；OTHER 20.00
            for s, c in ((SYM, 10.00), (OTHER, 20.00)):
                M.save_local_bars(s, {DAY: {"ts": DAY, "open": c, "high": c, "low": c,
                                            "close": c, "volume": 1e6, "src": "mkt"}})
            M._BARS_MEM.clear(); M._BARS_STAT.clear()
            # 分钟缓存：SYM 已收盘确认；OTHER 未确认（模拟 12-31 历史日）
            for s, cf in ((SYM, True), (OTHER, False)):
                doc = {"symbol": s, "date": DAY, "scale": 5, "source": "sina",
                       "bars": [{"ts": DAY + "T15:00:00", "open": 1, "high": 1, "low": 1,
                                 "close": 1, "volume": 1}]}
                if cf:
                    doc["close_confirmed_at"] = DAY + "T15:05:01+08:00"
                C.atomic_write_json(f"{td}/cache/minute/{DAY}/{s}.json", doc)
            n = K.prime_confirmed_close_marks(e, DAY, cfg)
            assert n == 1 and abs(e.bars[SYM]["close"] - 10.00) < 1e-9, (n, e.bars[SYM])
            assert abs(e.bars[OTHER]["close"] - 20.20) < 1e-9, e.bars[OTHER]
            # 已收盘：不新增 DAY_SNAPSHOT、不造单
            assert e.db.execute("SELECT count(*) FROM events WHERE type='DAY_SNAPSHOT'").fetchone()[0] == 0
            assert not [o for o in e.orders.values() if o.get("state") in ("open", "pending")]
            proj = json.loads(e.db.execute(
                "SELECT v FROM state WHERE k='projection'").fetchone()[0])
            assert abs(proj["marks"][SYM] - 10.00) < 1e-9
            e.db.close()
        finally:
            K.STATE_DIR, K.LEDGERS_DIR, K.REGISTRY_P, K.INTRADAY_STATUS_P, C.BASE = old
            K._ENG_CACHE.clear(); K._ENG_CACHE.update(cache)
            M._BARS_MEM.clear(); M._BARS_STAT.clear()
    return {"confirmed_symbol_updated": SYM, "unconfirmed_symbol_kept": OTHER}


def case_residual3():
    """同值换源不清 journal/selected_sources；有差异才是 source_change；尾部 mkt 恢复走升级。"""
    old_base = C.BASE
    try:
        with tempfile.TemporaryDirectory(prefix="residual3-") as td:
            C.BASE = td
            os.makedirs(td + "/state")
            prior = "2026-12-30"
            C.atomic_write_json(td + "/state/sources_health.json", {
                "date": prior, "ready": True, "ready_asof": prior,
                "selected_sources": {SYM: {prior: "d093"}}})
            base = {"ts": prior, "open": 10, "high": 10, "low": 10, "close": 10.0,
                    "volume": 1_000_000.0, "amount": 10e6}
            local = {prior: dict(base, src="d093")}
            b = dict(base, src="mkt", volume=1_000_000.0)
            ev = M._merge_cache_bar(local, prior, b, tail_day=False)
            assert ev["kind"] == "same_value_source_change" and ev["same_value"] is True, ev
            assert local[prior]["src"] == "d093", "同值换源不得改写原 bar 的 src"
            M._record_cache_events([dict(ev, symbol=SYM)])
            jpath = Path(td) / "state/bar_source_events.jsonl"
            assert not jpath.exists() or jpath.read_text().strip() == "", "同值换源不得写 journal"
            health = C.read_json(td + "/state/sources_health.json", {})
            assert health["selected_sources"][SYM][prior] == "d093", "selected_sources 不因同值换源改变"
            g = health["cache_guard"]
            assert g["same_value_source_changes_total"] == 1
            assert g["last_events"] == [], g["last_events"]
            # 真差异（close 不同）→ source_change 写 journal
            local2 = {prior: dict(base, src="d093")}
            b2 = dict(base, close=10.5, src="mkt")
            ev2 = M._merge_cache_bar(local2, prior, b2, tail_day=False)
            assert ev2["kind"] == "source_change", ev2
            M._record_cache_events([dict(ev2, symbol=SYM)])
            rows = [json.loads(x) for x in jpath.read_text().splitlines() if x.strip()]
            assert len(rows) == 1 and rows[0]["kind"] == "source_change", rows
            health = C.read_json(td + "/state/sources_health.json", {})
            assert health["selected_sources"][SYM][prior] == "mkt"
            assert health["cache_guard"]["last_events"][-1]["kind"] == "source_change"
            # 尾部就绪日：被同值 d093 顶替后 mkt 恢复 → 留痕升级回 mkt（旧值保留）
            day = "2099-01-07"
            local3 = {day: {"ts": day, "open": 10, "high": 10, "low": 10, "close": 10.0,
                            "volume": 1_000_000.0, "src": "d093"}}
            ev3 = M._merge_cache_bar(local3, day, dict(base, ts=day, src="mkt"),
                                     tail_day=True)
            assert ev3["kind"] == "source_upgrade" and ev3["reason"] == "tail_day_source_preferred_upgrade", ev3
            assert local3[day]["src"] == "mkt" and local3[day]["volume"] == 1_000_000.0
            up = local3[day]["source_upgraded"]
            assert up["from"] == "d093" and up["to"] == "mkt" and up["previous_close"] == 10.0
            return {"same_value_kind": ev["kind"], "journal_rows": len(rows),
                    "real_change_kind": ev2["kind"], "tail_upgrade": ev3["reason"]}
    finally:
        C.BASE = old_base
        M._BARS_MEM.clear(); M._BARS_STAT.clear()


def case_hint4():
    """退市账本残留 open 单以 reason=signal_retired 清退；活跃账本不动。"""
    with tempfile.TemporaryDirectory(prefix="hint4-") as td:
        old = (K.STATE_DIR, K.LEDGERS_DIR, K.REGISTRY_P, C.BASE)
        cache = dict(K._ENG_CACHE)
        try:
            C.BASE = td
            K.STATE_DIR = td + "/state"
            K.LEDGERS_DIR = K.STATE_DIR + "/ledgers"
            K.REGISTRY_P = K.STATE_DIR + "/registry.json"
            os.makedirs(K.LEDGERS_DIR)
            K._ENG_CACHE.clear()
            C.atomic_write_json(K.REGISTRY_P, {"dead__x": {"present": False, "meta": {}},
                                               "live__y": {"present": True, "meta": {}}})
            cfg = C.load_config()
            for kind, sid in (("sig", "dead__x"), ("sig", "live__y")):
                cfg["signal_account"] = cfg.get("signal_account") or {}
                e = K.get_engine(sid, "sig", cfg)
                e.bars = {SYM: bar(SYM, DAY, "15:00:00", 10.0)}
                e.marks = {SYM: 10.0}
                e.trading_day = DAY
                r = e.submit_target({"strategy_version": "t", "reason": "hint4测试挂单",
                                     "targets": [{"symbol": SYM, "weight": 0.05, "declare": True}]})
                assert r["ok"] and r["orders"], r
            reg = C.read_json(K.REGISTRY_P, {})
            out = K.cancel_retired_signal_orders(reg, cfg)
            assert out == {"dead__x": 1}, out
            dead = K.get_engine("dead__x", "sig", cfg)
            live = K.get_engine("live__y", "sig", cfg)
            assert not [o for o in dead.orders.values() if o.get("state") == "open"]
            assert [o for o in live.orders.values() if o.get("state") == "open"]
            ev = dead.db.execute("SELECT payload FROM events WHERE type='ORDER_CANCELED'").fetchone()
            assert json.loads(ev[0])["reason"] == "signal_retired", ev
            for e_ in (dead, live):
                e_.db.close()
            return {"canceled": out, "reason": "signal_retired"}
        finally:
            K.STATE_DIR, K.LEDGERS_DIR, K.REGISTRY_P, C.BASE = old
            K._ENG_CACHE.clear(); K._ENG_CACHE.update(cache)


if __name__ == "__main__":
    out = {"residual1": case_residual1(), "residual2": case_residual2(),
           "residual3": case_residual3(), "hint4": case_hint4()}
    print(json.dumps({"ok": True, "network_access": False,
                      "production_ledger_written": False, "cases": out},
                     ensure_ascii=False, indent=2))
