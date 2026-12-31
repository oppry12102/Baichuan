#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""收盘确认 F/G/H 三条残留回归（a1de mail#2718；零生产写入、无网络）。

  F. src/server.py intraday_loop：core.intraday_run_once 的 res["close_unconfirmed"] 是
     标的清单 list。旧代码 `int(list)` → TypeError 被外层 except 吞 → intraday_status.phase
     停 error、close_retry 节流设不上（每 20s 全量重抓）、done_slot 设不上。
     修后：list 取 len；有未确认节流 ≥60s 一次；0 未确认 1 次收槽、无 error。
  G. core._intraday_ledger_symbols：prog["intraday_syms"] 兜底带日期过滤（prog.intraday_date
     == date）→ 新交易日首 tick 不再带上一日独有标的进 need_syms（防 15:05 无端整日推迟）。
  H. core.intraday_run_once 写 intraday_status：同日空 tick（本 tick 无 bar 喂入）不得把
     上一 tick 的 last_bar_ts/bars_fed/engines/fetch 冲掉。
  后续（mail#2780 G2）：目标已重放时同日 prog 也不并回已退出标的；完整兜底只留给
  current_target.targets 为空的目标未重放恢复路径。
"""
import json
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "src"))
import common as C  # noqa: E402
import core as K  # noqa: E402
import minute as MIN  # noqa: E402
import market as M  # noqa: E402
import server as SV  # noqa: E402

D, PREV = "2099-01-05", "2099-01-02"
A, B = "sh600000", "sh688836"
STALE, TRUTH = 11.53, 11.58


def bar(sym, day, ts, o, h, l, c, v):
    return {"symbol": sym, "ts": f"{day}T{ts}", "open": o, "high": h, "low": l,
            "close": c, "volume": v}


# ---------------- F：intraday_loop 消费 list 不再 TypeError ----------------
def case_f(list_len):
    rec = {"run_once": 0, "phases": [], "tt": []}
    clock = {"t": datetime(2027, 1, 4, 15, 5, 5, tzinfo=K.C.BJ)}
    tsec = {"v": 1_000_000.0}

    def fr(**kw):
        rec["run_once"] += 1
        rec["tt"].append(clock["t"].strftime("%H:%M:%S"))
        return {"date": "2027-01-04",
                "engines": {"mother": {"fed_ts": 0, "last_ts": "2027-01-04T14:55:00"}},
                "skipped_done": [], "errors": [], "bars_fed": 0,
                "close_unconfirmed": ["sh600000"] * list_len,
                "close_deferred": ["mother"] if list_len else []}

    def fw(**kw):
        rec["phases"].append(kw.get("phase"))
        return kw

    def fs(s):
        s = max(1, int(s))
        clock["t"] = clock["t"] + timedelta(seconds=s)
        tsec["v"] += s
        if clock["t"].strftime("%H:%M:%S") >= "15:30:00":
            raise SystemExit

    old = (C.now_bj, K.intraday_now, K.intraday_run_once, K.write_intraday_status,
           K.write_status, time.sleep, time.time)
    C.now_bj = lambda: clock["t"]
    K.intraday_now = lambda *a, **k: True
    K.intraday_run_once = fr
    K.write_intraday_status = fw
    K.write_status = lambda **kw: None
    time.sleep = fs
    time.time = lambda: tsec["v"]
    try:
        try:
            SV.intraday_loop()
        except SystemExit:
            pass
    finally:
        (C.now_bj, K.intraday_now, K.intraday_run_once, K.write_intraday_status,
         K.write_status, time.sleep, time.time) = old
    return rec


def test_f():
    with_unconf = case_f(1)
    none_unconf = case_f(0)
    out = {"F_1_unconfirmed": {
        "run_once_calls": with_unconf["run_once"],
        "n_phase_error": sum(1 for x in with_unconf["phases"] if x == "error"),
        "first6_ticks": with_unconf["tt"][:6]},
        "F_0_unconfirmed": {
            "run_once_calls": none_unconf["run_once"],
            "n_phase_error": sum(1 for x in none_unconf["phases"] if x == "error"),
            "first6_ticks": none_unconf["tt"][:6]}}
    # 节流 ≥60s：15:05:05 起每分钟 1 次（15:05→15:30 约 25 次），不是每 20s 75 次
    assert out["F_1_unconfirmed"]["n_phase_error"] == 0, out
    assert 20 <= out["F_1_unconfirmed"]["run_once_calls"] <= 26, out
    assert out["F_1_unconfirmed"]["first6_ticks"][:3] == ["15:05:05", "15:06:05", "15:07:05"], out
    assert out["F_0_unconfirmed"]["run_once_calls"] == 1, out
    assert out["F_0_unconfirmed"]["n_phase_error"] == 0, out
    return out


# ---------------- G：prog.intraday_syms 兜底带日期过滤 ----------------
def _setup(td):
    C.get_engine_cls()
    C.BASE = td
    for sub in ("state", "state/ledgers", f"cache/minute/{D}", "cache/bars",
                "cache/actions", "cache/val", "reports", "web", "ops", "data_plane"):
        os.makedirs(f"{td}/{sub}", exist_ok=True)
    K.STATE_DIR = td + "/state"
    K.LEDGERS_DIR = td + "/state/ledgers"
    K.REGISTRY_P = td + "/state/registry.json"
    K.INTRADAY_STATUS_P = td + "/state/intraday_status.json"
    K._ENG_CACHE.clear()
    M._FETCHED_TAIL.clear(); M._LAST_FETCH.clear(); M._BARS_MEM.clear()
    C.atomic_write_json(K.REGISTRY_P, {})
    cfg = C.load_config()
    cfg["execution"]["mode"] = "intraday"
    cfg["execution"]["close_confirm_hms"] = "15:05:00"
    cfg["mother"]["cash_initial"] = 1_000_000
    cfg["engine_common"]["max_single_weight"] = 0.95
    for s, c in ((A, 11.45), (B, 660.0)):
        M.save_local_bars(s, {PREV: {"ts": PREV, "open": c, "high": c, "low": c, "close": c,
                                     "volume": 9e7, "prev_close": c * 0.99, "src": "mkt",
                                     "sources": {"price": "mkt", "volume": "mkt"}}})
    M.fetch_remote_pair = lambda *a, **k: (
        {}, {"selected": "none", "errors": {}, "dates": {"d093": [], "mkt": []}},
        {"d093": {}, "mkt": {}})
    return cfg


def _restore(old):
    (C.BASE, _c, M.fetch_remote_pair, MIN.fetch_minutes, _t, _l, _m,
     K.STATE_DIR, K.LEDGERS_DIR, K.REGISTRY_P, K.INTRADAY_STATUS_P) = old
    K._ENG_CACHE.clear(); K._ENG_CACHE.update(_c)
    M._FETCHED_TAIL.clear(); M._FETCHED_TAIL.update(_t)
    M._LAST_FETCH.clear(); M._LAST_FETCH.update(_l)
    M._BARS_MEM.clear(); M._BARS_MEM.update(_m)


def test_g():
    td = tempfile.mkdtemp(prefix="close-confirm-fgh-g-")
    old = (C.BASE, dict(K._ENG_CACHE), M.fetch_remote_pair, MIN.fetch_minutes,
           dict(M._FETCHED_TAIL), dict(M._LAST_FETCH), dict(M._BARS_MEM),
           K.STATE_DIR, K.LEDGERS_DIR, K.REGISTRY_P, K.INTRADAY_STATUS_P)
    try:
        cfg = _setup(td)
        e = K.get_engine("mother", "mother", cfg)
        for s, c, q in ((A, 11.45, 10000), (B, 660.0, 200)):
            e.bars[s] = {"symbol": s, "ts": PREV, "open": c, "high": c, "low": c, "close": c,
                         "volume": 1, "prev_close": c * 0.99}
            e.prev_close[s] = c
            e.pos[s] = {"qty": q, "avail": q, "last_price": c, "sector": None}
            e.marks[s] = c
        e.trading_day = PREV
        e.cash = 1_000_000 - 10000 * 11.45 - 200 * 660.0
        r = e.submit_target({"strategy_version": "x", "reason": "fgh G probe",
                             "targets": [{"symbol": A, "weight": 0.5, "declare": True},
                                         {"symbol": B, "weight": 0.4, "declare": True}]})
        assert r["ok"], r
        p = K.get_prog(e)
        p.update(last_decided_asof=D, last_bar_date=D, intraday_date=D,
                 intraday_last_ts=f"{D}T15:00:00", intraday_fills=0,
                 intraday_done_date=D, intraday_syms=[A, B])
        K.set_prog(e, p)
        # 次日：目标只剩 A，B 不在持仓也不在目标
        e.pos.pop(B, None); e.marks.pop(B, None)
        e.current_target = {"target_id": "tgt-d2", "asof": D,
                            "targets": [{"symbol": A, "weight": 0.5, "declare": True}]}
        e.orders = {k: v for k, v in e.orders.items() if v.get("symbol") != B}
        p = K.get_prog(e)
        p.update(intraday_done_date=None, intraday_date=None, intraday_last_ts=None)
        p.pop("intraday_done_date", None)
        K.set_prog(e, p)
        syms = K._intraday_ledger_symbols(e, K.get_prog(e), date=D)
        out = {"G_D2_ledger_symbols": syms, "G_stale_symbol_leaked": B in syms,
               "G_true_symbols": [A]}
        assert B not in syms and syms == [A], out
        # 同日目标已重放：mail#2780 G2 后不再并回已退出 B。
        p = K.get_prog(e); p["intraday_date"] = D; K.set_prog(e, p)
        syms_same = K._intraday_ledger_symbols(e, K.get_prog(e), date=D)
        out["G_same_day_replayed_excludes_stale"] = B not in syms_same
        assert B not in syms_same and syms_same == [A], out
        # 目标未重放（cur.targets 空）才启用完整 prog 恢复保险，B 不得漏喂。
        target_saved = e.current_target
        try:
            e.current_target = {"targets": []}
            syms_unreplayed = K._intraday_ledger_symbols(e, K.get_prog(e), date=D)
            out["G_same_day_unreplayed_fallback_keeps"] = B in syms_unreplayed
            assert B in syms_unreplayed, out
        finally:
            e.current_target = target_saved
        e.db.close()
        return out
    finally:
        _restore(old)
        shutil.rmtree(td, ignore_errors=True)


# ---------------- H：同日空 tick 不冲掉 intraday_status 摘要 ----------------
def test_h():
    td = tempfile.mkdtemp(prefix="close-confirm-fgh-h-")
    old = (C.BASE, dict(K._ENG_CACHE), M.fetch_remote_pair, MIN.fetch_minutes,
           dict(M._FETCHED_TAIL), dict(M._LAST_FETCH), dict(M._BARS_MEM),
           K.STATE_DIR, K.LEDGERS_DIR, K.REGISTRY_P, K.INTRADAY_STATUS_P)
    try:
        cfg = _setup(td)
        stale = [bar(A, D, "14:50:00", 11.55, 11.6, 11.5, 11.55, 3e6),
                 bar(A, D, "14:55:00", 11.55, 11.6, 11.5, 11.55, 3e6),
                 bar(A, D, "15:00:00", 11.56, 11.6, 11.5, STALE, 2e6)]
        C.atomic_write_json(f"{td}/cache/minute/{D}/{A}.json",
                            {"symbol": A, "date": D, "scale": 5, "source": "sina",
                             "fetched_at": D + "T15:00:27+08:00", "bars": stale})
        e = K.get_engine("mother", "mother", cfg)
        e.bars[A] = {"symbol": A, "ts": PREV, "open": 11.4, "high": 11.5, "low": 11.3,
                     "close": 11.45, "volume": 1, "prev_close": 11.36}
        e.prev_close[A] = 11.45; e.trading_day = PREV
        e.pos[A] = {"qty": 10000, "avail": 10000, "last_price": 11.45, "sector": None}
        e.marks[A] = 11.45; e.cash = 1_000_000 - 10000 * 11.45
        r = e.submit_target({"strategy_version": "x", "reason": "fgh H probe",
                             "targets": [{"symbol": A, "weight": 0.95, "declare": True}]})
        assert r["ok"], r
        p = K.get_prog(e); p.update(last_decided_asof=PREV, last_bar_date=PREV, intraday_fills=0)
        K.set_prog(e, p)
        fresh = [dict(x) for x in stale]
        fresh[-1] = bar(A, D, "15:00:00", 11.56, 11.62, 11.5, TRUTH, 4.1e6)
        idx = cfg["universe"].get("index_symbol", "sh000300")
        MIN.fetch_minutes = lambda s, date, **k: (stale if s == idx else fresh, "sina", None)
        K.intraday_run_once(date=D, now=C.get_parse_cn_ts()(D + "T15:00:05"), cfg=cfg,
                            minutes_override=None, engines_filter=["mother"], write_status=True)
        K.intraday_run_once(date=D, now=C.get_parse_cn_ts()(D + "T15:05:05"), cfg=cfg,
                            minutes_override=None, engines_filter=["mother"], write_status=True)
        s1 = C.read_json(K.INTRADAY_STATUS_P, {}) or {}
        K.intraday_run_once(date=D, now=C.get_parse_cn_ts()(D + "T15:10:05"), cfg=cfg,
                            minutes_override=None, engines_filter=["mother"], write_status=True)
        s2 = C.read_json(K.INTRADAY_STATUS_P, {}) or {}
        keys = ("phase", "last_bar_ts", "bars_fed", "engines", "close_confirmed",
                "close_unconfirmed", "close_deferred")
        out = {"H_after_tick1": {k: s1.get(k) for k in keys},
               "H_after_tick2_empty": {k: s2.get(k) for k in keys},
               "H_fetch_cc_preserved": bool(((s2.get("fetch") or {}).get("close_confirmation"))),
               "H_empty_tick_flag": s2.get("empty_tick")}
        assert s1.get("last_bar_ts") == f"{D}T15:00:00", out
        assert s2.get("last_bar_ts") == s1.get("last_bar_ts"), out
        assert s2.get("bars_fed") == s1.get("bars_fed"), out
        assert s2.get("engines") == s1.get("engines"), out
        assert (s2.get("fetch") or {}).get("close_confirmation"), out
        assert s2.get("empty_tick") is True, out
        cc = json.loads(Path(f"{td}/state/close_confirmation_{D}.json").read_text())
        out["H_file"] = {k: cc.get(k) for k in ("n_confirmed", "n_failed")}
        assert cc["n_confirmed"] == 1 and cc["n_failed"] == 0, out
        e.db.close()
        return out
    finally:
        _restore(old)
        shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    res = {"F_loop_cu_list": test_f(), "G_stale_syms": test_g(), "H_empty_tick_status": test_h()}
    print(json.dumps({"ok": True, "case": "close_confirm_fgh", "result": res},
                     ensure_ascii=False, indent=1))
