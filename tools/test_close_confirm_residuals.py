#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""收盘确认三条残留回归（a1de mail#2546；零生产写入、无网络）。

  A. 15:05 重抓失败（bars=None）不得回退盖 close_confirmed_at / close_source=sina：
     记 close_confirm_failed_at + close_confirm_error，meta.failed=1、errors[sym]、
     cache_fallback 列出该只；summary n_confirmed=0、n_failed=1。
  B. 重抓拿到 bars 但末根≠15:00（missing_15:00）或重抓失败时 intraday_run_once
     不喂 15:00 → 不写 DAY_SNAPSHOT、intraday_last_ts 停 14:55、res.close_deferred 含该账本、
     res.close_unconfirmed 含该只；随后 settle 的 advance_engine_bars 走
     intraday_partial_close 用官方日线 close 补喂 → DAY_SNAPSHOT mark=官方 close。
  C. close_confirmation_summary 在官方日线入库后重算：validate.checked=1/mismatch=0；
     close_source='cache' 的旧缓存盖章不算确认（n_cache_fallback）。
"""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "src"))
import common as C  # noqa: E402
import core as K  # noqa: E402
import minute as MIN  # noqa: E402
import market as M  # noqa: E402

D, PREV, S = "2099-01-05", "2099-01-02", "sh600000"
STALE, TRUTH, OFFICIAL = 11.53, 11.58, 11.60


def bar(sym, day, ts, o, h, l, c, v):
    return {"symbol": sym, "ts": f"{day}T{ts}", "open": o, "high": h, "low": l,
            "close": c, "volume": v}


def _setup(td, cfg):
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
    M.save_local_bars(S, {PREV: {"ts": PREV, "open": 11.4, "high": 11.5, "low": 11.3,
                                 "close": 11.45, "volume": 90_000_000, "prev_close": 11.36,
                                 "src": "mkt", "sources": {"price": "mkt", "volume": "mkt"}}})
    stale = [bar(S, D, "14:50:00", 11.55, 11.6, 11.5, 11.55, 3e6),
             bar(S, D, "14:55:00", 11.55, 11.6, 11.5, 11.55, 3e6),
             bar(S, D, "15:00:00", 11.56, 11.6, 11.5, STALE, 2e6)]
    C.atomic_write_json(f"{td}/cache/minute/{D}/{S}.json",
                        {"symbol": S, "date": D, "scale": 5, "source": "sina",
                         "fetched_at": D + "T15:00:27+08:00", "bars": stale})
    e = K.get_engine("mother", "mother", cfg)
    e.bars[S] = {"symbol": S, "ts": PREV, "open": 11.4, "high": 11.5, "low": 11.3,
                 "close": 11.45, "volume": 1, "prev_close": 11.36}
    e.prev_close[S] = 11.45; e.trading_day = PREV
    e.pos[S] = {"qty": 10000, "avail": 10000, "last_price": 11.45, "sector": None}
    e.marks[S] = 11.45; e.cash = 1_000_000 - 10000 * 11.45
    r = e.submit_target({"strategy_version": "x", "reason": "residual repro",
                         "targets": [{"symbol": S, "weight": 0.95, "declare": True}]})
    assert r["ok"], r
    p = K.get_prog(e); p.update(last_decided_asof=PREV, last_bar_date=PREV, intraday_fills=0)
    K.set_prog(e, p)
    return e, stale


def _snap(e):
    row = e.db.execute(
        "select payload from events where type='DAY_SNAPSHOT' "
        "and json_extract(payload,'$.ts') like ?", (D + "%",)).fetchone()
    if not row:
        return None
    sp = json.loads(row[0])
    return {"mark": (sp.get("positions") or [{}])[0].get("last"), "equity": sp.get("equity")}


def run_case(mode):
    td = tempfile.mkdtemp(prefix="close-confirm-res-")
    old = (C.BASE, dict(K._ENG_CACHE), M.fetch_remote_pair, MIN.fetch_minutes,
           dict(M._FETCHED_TAIL), dict(M._LAST_FETCH), dict(M._BARS_MEM),
           K.STATE_DIR, K.LEDGERS_DIR, K.REGISTRY_P, K.INTRADAY_STATUS_P)
    try:
        C.get_engine_cls()
        C.BASE = td
        cfg = C.load_config()
        cfg["execution"]["mode"] = "intraday"
        cfg["execution"]["close_confirm_hms"] = "15:05:00"
        cfg["mother"]["cash_initial"] = 1_000_000
        cfg["engine_common"]["max_single_weight"] = 0.95
        e, stale = _setup(td, cfg)
        M.fetch_remote_pair = lambda *a, **k: (
            {}, {"selected": "none", "errors": {}, "dates": {"d093": [], "mkt": []}},
            {"d093": {}, "mkt": {}})
        idx = cfg["universe"].get("index_symbol", "sh000300")
        if mode == "timeout":
            MIN.fetch_minutes = (lambda s, date, **k:
                                 (stale, "sina", None) if s == idx
                                 else (None, None, "timeout"))
        else:
            short = [x for x in stale if x["ts"].endswith("14:55:00")]
            MIN.fetch_minutes = (lambda s, date, **k:
                                 ((stale if s == idx else short), "sina", None))
        # 15:00 tick：未收口末根写入分钟缓存（不写快照）
        K.intraday_run_once(date=D, now=C.get_parse_cn_ts()(D + "T15:00:05"), cfg=cfg,
                            minutes_override=None, engines_filter=["mother"], write_status=False)
        assert _snap(e) is None, _snap(e)
        # 15:05 tick：本 tick 重抓失败 → 不得喂 15:00、不得写快照、不得盖章
        rr = K.intraday_run_once(date=D, now=C.get_parse_cn_ts()(D + "T15:05:05"), cfg=cfg,
                                 minutes_override=None, engines_filter=["mother"], write_status=False)
        doc = json.loads(Path(f"{td}/cache/minute/{D}/{S}.json").read_text())
        cmeta = rr["fetch"]["close_confirmation"]
        summ = json.loads(Path(f"{td}/state/close_confirmation_{D}.json").read_text())
        prog = K.get_prog(e)
        out = {
            "mode": mode,
            "snapshot_after_1505": _snap(e),
            "intraday_last_ts": prog.get("intraday_last_ts"),
            "intraday_done_date": prog.get("intraday_done_date"),
            "close_deferred": rr.get("close_deferred"),
            "close_unconfirmed": rr.get("close_unconfirmed"),
            "engine_close_deferred": (rr["engines"].get("mother") or {}).get("close_deferred"),
            "close_confirmed_at": doc.get("close_confirmed_at"),
            "close_confirm_failed_at": doc.get("close_confirm_failed_at"),
            "close_confirm_error": doc.get("close_confirm_error"),
            "close_source": doc.get("close_source"),
            "minute_close_unchanged": doc["bars"][-1]["close"],
            "meta": {k: cmeta.get(k) for k in ("confirmed", "failed", "errors", "cache_fallback")},
            "summary": {k: summ.get(k) for k in ("n_confirmed", "n_failed", "n_cache_fallback",
                                                 "close_source", "self_referential")},
        }
        # 断言 A/B
        assert out["snapshot_after_1505"] is None, out
        assert out["intraday_last_ts"] == f"{D}T14:55:00", out
        assert out["intraday_done_date"] is None, out
        assert out["close_confirmed_at"] is None and out["close_confirm_failed_at"], out
        assert out["close_source"] is None, out
        assert out["minute_close_unchanged"] == STALE, out
        assert cmeta["confirmed"] == 0 and cmeta["failed"] == 1 and S in cmeta["errors"], out
        assert (S in cmeta["cache_fallback"]) == (mode == "timeout"), out
        assert summ["n_confirmed"] == 0 and summ["n_failed"] == 1, out
        assert "mother" in (rr.get("close_deferred") or []), out
        assert S in (rr.get("close_unconfirmed") or []), out
        assert (rr["engines"].get("mother") or {}).get("close_deferred") is True, out
        # 残留B 第二段：settle 的 advance_engine_bars 用官方日线 close 补喂 15:00
        panels = {"dates": [PREV, D], "eng_by_date": {D: {S: {
            "ts": D, "open": 11.56, "high": 11.62, "low": 11.5, "close": OFFICIAL,
            "volume": 4.2e6, "prev_close": 11.45, "src": "mkt"}}}}
        perf = {"perf": {}, "mother_rows": []}
        K.advance_engine_bars(e, "mother", "mother", D, [PREV, D], panels,
                              {PREV: 1.0, D: 1.0}, cfg, perf)
        sp = _snap(e)
        prog2 = K.get_prog(e)
        out["settle_snapshot"] = sp
        out["settle_partial_close"] = bool(prog2.get("intraday_partial_close_date") == D)
        out["exec_path"] = (perf["mother_rows"][0].get("exec_path") if perf["mother_rows"] else None)
        assert sp and abs(sp["mark"] - OFFICIAL) < 1e-9, out
        assert prog2.get("intraday_partial_close_date") == D, out
        assert out["exec_path"] == "intraday_partial_close", out
        # 残留C：官方日线入库后 summary 重算 validate 看得到一致
        M.save_local_bars(S, {D: {"ts": D, "open": 11.56, "high": 11.62, "low": 11.5,
                                  "close": OFFICIAL, "volume": 4.2e6, "prev_close": 11.45,
                                  "src": "mkt"}})
        M._BARS_MEM.clear(); M._BARS_STAT.clear()
        C.atomic_write_json(f"{td}/cache/minute/{D}/{S}.json", dict(
            doc, close_confirmed_at=C.now_bj().isoformat(), close_source="mkt",
            bars=[dict(doc["bars"][0]), dict(doc["bars"][1]),
                  dict(doc["bars"][2], close=OFFICIAL, high=11.62)]))
        summ2 = MIN.close_confirmation_summary(D, [S])
        out["summary_after_official"] = {k: summ2.get(k) for k in
                                         ("n_confirmed", "validate", "close_source")}
        assert summ2["n_confirmed"] == 1 and summ2["validate"]["checked"] == 1, out
        assert summ2["validate"]["mismatch"] == 0, out
        # 残留A 续：close_source='cache' 的旧式盖章不算确认
        C.atomic_write_json(f"{td}/cache/minute/{D}/{S}.json", dict(
            doc, close_confirmed_at=C.now_bj().isoformat(), close_source="cache"))
        summ3 = MIN.close_confirmation_summary(D, [S])
        out["summary_cache_stamped"] = {k: summ3.get(k) for k in
                                        ("n_confirmed", "n_cache_fallback", "close_source")}
        assert summ3["n_confirmed"] == 0 and summ3["n_cache_fallback"] == 1, out
        e.db.close()
        return out
    finally:
        (C.BASE, _c, M.fetch_remote_pair, MIN.fetch_minutes, _t, _l, _m,
         K.STATE_DIR, K.LEDGERS_DIR, K.REGISTRY_P, K.INTRADAY_STATUS_P) = old
        K._ENG_CACHE.clear(); K._ENG_CACHE.update(_c)
        M._FETCHED_TAIL.clear(); M._FETCHED_TAIL.update(_t)
        M._LAST_FETCH.clear(); M._LAST_FETCH.update(_l)
        M._BARS_MEM.clear(); M._BARS_MEM.update(_m)
        shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    res = {"timeout_refetch": run_case("timeout"),
           "missing_1500": run_case("missing_15:00")}
    print(json.dumps({"ok": True, "case": "close_confirm_residuals", "result": res},
                     ensure_ascii=False, indent=1))
