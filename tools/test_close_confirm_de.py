#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""收盘确认 D/E 两条残留回归（a1de mail#2634；零生产写入、无网络）。

  D. 15:05 之后「无事可做」的 tick（全部账本 intraday_done_date==date → need_syms 空，
     如 15:05–15:30 重启丢了 intraday_loop.done_slot / 手工调用）不得进 15:05 段：
     旧代码 close_syms=[] → refresh_close_minutes([]) → close_confirmation_summary(date, [])
     → 把 state/close_confirmation_<date>.json 重写成 n_confirmed=0/n_failed=0 的全 0 文件
     （真失败也会被抹掉）。修后：空集跳过，文件内容一字不变；fmeta 记 skipped。
    汇总口径改为全目录（syms=None），不随本 tick 子集缩水。
  E. 判据改成「该账本 syms 全集」：任一标的未确认（15:05 重抓失败 / 缺 15:00 / 整日无
     分钟缓存）→ 该账本 15:00 批整日推迟、不写 DAY_SNAPSHOT、不标 done；失败即使没有
     旧缓存文件也写占位失败戳 → summary n_failed/failed_symbols 可见；下一 tick 仍报
     close_unconfirmed（loop 继续节流重抓）；重抓恢复则正常喂 15:00 走 intraday；
     整天没成 → settle 的 advance_engine_bars 走 intraday_partial_close 官方日线补喂。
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

D, PREV = "2099-01-05", "2099-01-02"
A, B = "sh600000", "sh688836"
STALE, TRUTH = 11.53, 11.58
B_PREV, B_NO1500, B_OFFICIAL = 660.0, 668.80, 676.58


def bar(sym, day, ts, o, h, l, c, v):
    return {"symbol": sym, "ts": f"{day}T{ts}", "open": o, "high": h, "low": l,
            "close": c, "volume": v}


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
    for s, c in ((A, 11.45), (B, B_PREV)):
        M.save_local_bars(s, {PREV: {"ts": PREV, "open": c, "high": c, "low": c, "close": c,
                                     "volume": 9e7, "prev_close": c * 0.99, "src": "mkt",
                                     "sources": {"price": "mkt", "volume": "mkt"}}})
    M.fetch_remote_pair = lambda *a, **k: (
        {}, {"selected": "none", "errors": {}, "dates": {"d093": [], "mkt": []}},
        {"d093": {}, "mkt": {}})
    return cfg


def _mk_engine(cfg, syms_weights):
    e = K.get_engine("mother", "mother", cfg)
    for s, c, q in syms_weights:
        e.bars[s] = {"symbol": s, "ts": PREV, "open": c, "high": c, "low": c, "close": c,
                     "volume": 1, "prev_close": c * 0.99}
        e.prev_close[s] = c
        e.pos[s] = {"qty": q, "avail": q, "last_price": c, "sector": None}
        e.marks[s] = c
    e.trading_day = PREV
    e.cash = 1_000_000 - sum(q * c for _, c, q in syms_weights)
    r = e.submit_target({"strategy_version": "x", "reason": "D/E probe",
                         "targets": [{"symbol": s, "weight": w, "declare": True}
                                     for s, w in ((A, 0.5), (B, 0.4))]})
    assert r["ok"], r
    p = K.get_prog(e); p.update(last_decided_asof=PREV, last_bar_date=PREV, intraday_fills=0)
    K.set_prog(e, p)
    return e


def _snap(e):
    row = e.db.execute("select payload from events where type='DAY_SNAPSHOT' "
                       "and json_extract(payload,'$.ts') like ?", (D + "%",)).fetchone()
    if not row:
        return None
    sp = json.loads(row[0])
    return {x["symbol"]: x["last"] for x in (sp.get("positions") or [])}


def _wrap(fn):
    def run(*args):
        td = tempfile.mkdtemp(prefix="close-confirm-de-")
        old = (C.BASE, dict(K._ENG_CACHE), M.fetch_remote_pair, MIN.fetch_minutes,
               dict(M._FETCHED_TAIL), dict(M._LAST_FETCH), dict(M._BARS_MEM),
               K.STATE_DIR, K.LEDGERS_DIR, K.REGISTRY_P, K.INTRADAY_STATUS_P)
        try:
            return fn(td, *args)
        finally:
            (C.BASE, _c, M.fetch_remote_pair, MIN.fetch_minutes, _t, _l, _m,
             K.STATE_DIR, K.LEDGERS_DIR, K.REGISTRY_P, K.INTRADAY_STATUS_P) = old
            K._ENG_CACHE.clear(); K._ENG_CACHE.update(_c)
            M._FETCHED_TAIL.clear(); M._FETCHED_TAIL.update(_t)
            M._LAST_FETCH.clear(); M._LAST_FETCH.update(_l)
            M._BARS_MEM.clear(); M._BARS_MEM.update(_m)
            shutil.rmtree(td, ignore_errors=True)
    return run


@_wrap
def case_d(td):
    """D：确认成功后全账本 done 的下一 tick 不得把 close_confirmation 文件冲成全 0。"""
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
    r = e.submit_target({"strategy_version": "x", "reason": "D probe",
                         "targets": [{"symbol": A, "weight": 0.95, "declare": True}]})
    assert r["ok"], r
    p = K.get_prog(e); p.update(last_decided_asof=PREV, last_bar_date=PREV, intraday_fills=0)
    K.set_prog(e, p)
    fresh = [dict(x) for x in stale]
    fresh[-1] = bar(A, D, "15:00:00", 11.56, 11.62, 11.5, TRUTH, 4.1e6)
    idx = cfg["universe"].get("index_symbol", "sh000300")
    MIN.fetch_minutes = lambda s, date, **k: (stale if s == idx else fresh, "sina", None)
    ccp = Path(f"{td}/state/close_confirmation_{D}.json")
    K.intraday_run_once(date=D, now=C.get_parse_cn_ts()(D + "T15:00:05"), cfg=cfg,
                        minutes_override=None, engines_filter=["mother"], write_status=False)
    r1 = K.intraday_run_once(date=D, now=C.get_parse_cn_ts()(D + "T15:05:05"), cfg=cfg,
                             minutes_override=None, engines_filter=["mother"], write_status=False)
    f1 = json.loads(ccp.read_text())
    assert f1["n_confirmed"] == 1 and f1["n_failed"] == 0, f1
    r2 = K.intraday_run_once(date=D, now=C.get_parse_cn_ts()(D + "T15:10:05"), cfg=cfg,
                             minutes_override=None, engines_filter=["mother"], write_status=False)
    f2 = json.loads(ccp.read_text())
    out = {"tick1": {k: f1.get(k) for k in ("n_confirmed", "n_failed", "close_source")},
           "tick2_skipped_done": r2.get("skipped_done"),
           "tick2_close_unconfirmed": r2.get("close_unconfirmed"),
           "tick2_skipped_reason": (r2.get("fetch") or {}).get("close_confirmation_skipped"),
           "tick2": {k: f2.get(k) for k in ("n_confirmed", "n_failed", "close_source")},
           "file_identical": f1 == f2}
    assert r2.get("skipped_done") == ["mother"], out
    assert (r2.get("fetch") or {}).get("close_confirmation_skipped") == "no_symbols", out
    assert f2["n_confirmed"] == 1 and f2["n_failed"] == 0, out
    assert f1 == f2, out
    e.db.close()
    return out


@_wrap
def case_e(td, branch):
    """E：账本内 one 标的整日无分钟数据 / 末根只到 14:55 → 账本整日推迟 15:00。"""
    if True:
        cfg = _setup(td)
        stale = [bar(A, D, "14:50:00", 11.55, 11.6, 11.5, 11.55, 3e6),
                 bar(A, D, "14:55:00", 11.55, 11.6, 11.5, 11.55, 3e6),
                 bar(A, D, "15:00:00", 11.56, 11.6, 11.5, STALE, 2e6)]
        C.atomic_write_json(f"{td}/cache/minute/{D}/{A}.json",
                            {"symbol": A, "date": D, "scale": 5, "source": "sina",
                             "fetched_at": D + "T15:00:27+08:00", "bars": stale})
        if branch == "no1500":
            C.atomic_write_json(f"{td}/cache/minute/{D}/{B}.json",
                                {"symbol": B, "date": D, "scale": 5, "source": "sina",
                                 "bars": [bar(B, D, "14:50:00", 668.0, 669.0, 667.0, 668.5, 2e5),
                                          bar(B, D, "14:55:00", 668.5, 669.0, 668.0, B_NO1500, 2e5)]})
        e = _mk_engine(cfg, ((A, 11.45, 10000), (B, B_PREV, 200)))
        fresh = [dict(x) for x in stale]
        fresh[-1] = bar(A, D, "15:00:00", 11.56, 11.62, 11.5, TRUTH, 4.1e6)
        idx = cfg["universe"].get("index_symbol", "sh000300")
        state = {"recovered": False}

        def _fetch(s, date, **k):
            if s == idx:
                return stale, "sina", None
            if s == A:
                return fresh, "sina", None
            if s == B and state["recovered"]:
                return [bar(B, D, "15:00:00", 676.0, 679.0, 666.0, B_OFFICIAL, 2.1e6)], "sina", None
            if branch == "no1500" and s == B:
                return [bar(B, D, "14:55:00", 668.5, 669.0, 668.0, B_NO1500, 2e5)], "sina", None
            return None, None, "timeout"
        MIN.fetch_minutes = _fetch
        K.intraday_run_once(date=D, now=C.get_parse_cn_ts()(D + "T15:00:05"), cfg=cfg,
                            minutes_override=None, engines_filter=["mother"], write_status=False)
        r1 = K.intraday_run_once(date=D, now=C.get_parse_cn_ts()(D + "T15:05:05"), cfg=cfg,
                                 minutes_override=None, engines_filter=["mother"], write_status=False)
        prog = K.get_prog(e)
        summ = json.loads(Path(f"{td}/state/close_confirmation_{D}.json").read_text())
        out = {"branch": branch,
               "tick1_close_unconfirmed": r1.get("close_unconfirmed"),
               "tick1_close_deferred": r1.get("close_deferred"),
               "tick1_done": prog.get("intraday_done_date"),
               "tick1_last_ts": prog.get("intraday_last_ts"),
               "snapshot_after_1505": _snap(e),
               "summary": {k: summ.get(k) for k in ("n_confirmed", "n_failed",
                                                    "failed_symbols")}}
        assert B in (r1.get("close_unconfirmed") or []), out
        assert "mother" in (r1.get("close_deferred") or []), out
        assert prog.get("intraday_done_date") is None, out
        assert prog.get("intraday_last_ts") == f"{D}T14:55:00", out
        assert _snap(e) is None, out
        assert summ["n_failed"] == 1 and B in summ["failed_symbols"], out
        assert summ["n_confirmed"] == 1, out
        # 失败戳：即使整日无分钟缓存也建占位文件留痕
        bdoc = json.loads(Path(f"{td}/cache/minute/{D}/{B}.json").read_text())
        out["B_fail_mark"] = bool(bdoc.get("close_confirm_failed_at"))
        out["B_bars_len"] = len(bdoc.get("bars") or [])
        assert bdoc.get("close_confirm_failed_at") and not bdoc.get("close_confirmed_at"), bdoc
        # 下一 tick：仍需报 close_unconfirmed（loop 继续节流重抓，不会收 15:00 槽）
        r2 = K.intraday_run_once(date=D, now=C.get_parse_cn_ts()(D + "T15:06:05"), cfg=cfg,
                                 minutes_override=None, engines_filter=["mother"], write_status=False)
        out["tick2_close_unconfirmed"] = r2.get("close_unconfirmed")
        out["tick2_skipped_done"] = r2.get("skipped_done")
        assert B in (r2.get("close_unconfirmed") or []), out
        assert "mother" not in (r2.get("skipped_done") or []), out
        # 重抓恢复 → 正常喂 15:00，写快照（两标的都确认，走 intraday 而非 partial）
        state["recovered"] = True
        r3 = K.intraday_run_once(date=D, now=C.get_parse_cn_ts()(D + "T15:11:05"), cfg=cfg,
                                 minutes_override=None, engines_filter=["mother"], write_status=False)
        marks = _snap(e)
        out["recovered_marks"] = marks
        out["recovered_done"] = K.get_prog(e).get("intraday_done_date")
        bdoc2 = json.loads(Path(f"{td}/cache/minute/{D}/{B}.json").read_text())
        out["B_after_recover"] = {"confirmed": bool(bdoc2.get("close_confirmed_at")),
                                  "still_failed_mark": bool(bdoc2.get("close_confirm_failed_at"))}
        assert bdoc2.get("close_confirmed_at") and not bdoc2.get("close_confirm_failed_at"), bdoc2
        assert K.get_prog(e).get("intraday_done_date") == D, out
        assert marks and abs(marks[A] - TRUTH) < 1e-9 and abs(marks[B] - B_OFFICIAL) < 1e-9, out
        e.db.close()
        return out


@_wrap
def case_e_settle(td):
    """E 第二段：整天没确认成 → settle 走 intraday_partial_close 用官方日线补喂。"""
    cfg = _setup(td)
    stale = [bar(A, D, "14:50:00", 11.55, 11.6, 11.5, 11.55, 3e6),
             bar(A, D, "14:55:00", 11.55, 11.6, 11.5, 11.55, 3e6),
             bar(A, D, "15:00:00", 11.56, 11.6, 11.5, STALE, 2e6)]
    C.atomic_write_json(f"{td}/cache/minute/{D}/{A}.json",
                        {"symbol": A, "date": D, "scale": 5, "source": "sina",
                         "fetched_at": D + "T15:00:27+08:00", "bars": stale})
    e = _mk_engine(cfg, ((A, 11.45, 10000), (B, B_PREV, 200)))
    fresh = [dict(x) for x in stale]
    fresh[-1] = bar(A, D, "15:00:00", 11.56, 11.62, 11.5, TRUTH, 4.1e6)
    idx = cfg["universe"].get("index_symbol", "sh000300")
    MIN.fetch_minutes = lambda s, date, **k: (
        (stale, "sina", None) if s == idx else
        ((fresh, "sina", None) if s == A else (None, None, "timeout")))
    K.intraday_run_once(date=D, now=C.get_parse_cn_ts()(D + "T15:00:05"), cfg=cfg,
                        minutes_override=None, engines_filter=["mother"], write_status=False)
    K.intraday_run_once(date=D, now=C.get_parse_cn_ts()(D + "T15:05:05"), cfg=cfg,
                        minutes_override=None, engines_filter=["mother"], write_status=False)
    prog = K.get_prog(e)
    assert prog.get("intraday_done_date") is None and _snap(e) is None
    panels = {"dates": [PREV, D], "eng_by_date": {D: {
        A: {"ts": D, "open": 11.56, "high": 11.62, "low": 11.5, "close": TRUTH,
            "volume": 4.2e6, "prev_close": 11.45, "src": "mkt"},
        B: {"ts": D, "open": 668.0, "high": 679.0, "low": 666.0, "close": B_OFFICIAL,
            "volume": 3.1e6, "prev_close": 663.85, "src": "mkt"}}}}
    perf = {"perf": {}, "mother_rows": []}
    K.advance_engine_bars(e, "mother", "mother", D, [PREV, D], panels,
                          {PREV: 1.0, D: 1.0}, cfg, perf)
    marks = _snap(e)
    out = {"settle_marks": marks,
           "exec_path": (perf["mother_rows"][0].get("exec_path") if perf["mother_rows"] else None),
           "partial_close_date": K.get_prog(e).get("intraday_partial_close_date")}
    assert marks and abs(marks[A] - TRUTH) < 1e-9 and abs(marks[B] - B_OFFICIAL) < 1e-9, out
    assert out["exec_path"] == "intraday_partial_close", out
    e.db.close()
    return out


if __name__ == "__main__":
    res = {"D_summary_wipe": case_d(),
           "E_nocache": case_e("nocache"),
           "E_no1500": case_e("no1500"),
           "E_settle_official": case_e_settle()}
    print(json.dumps({"ok": True, "case": "close_confirm_de", "result": res},
                     ensure_ascii=False, indent=1))
