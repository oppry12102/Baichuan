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
  F. 官方权威只认 mkt/d093（a1de mail#2417 自指）：daily_map 的 D 行 src="sina"/无 src
     → 不得改 close/volume、无 close_correction（15:05 重抓值保留）；
  G. prime_confirmed_close_marks 跳过 sina 聚合行（cache/bars 当日行未确认时不拉回 marks）；
  H. validate_against_daily 跳过非官方日线行（不拿新浪聚合自证）；
  I. 端到端：15:05 官方日线未入库 → 快照 mark == 15:05 重抓真值，且 ensure_bars(allow_sina_fill=False)
     不会写出未确认的新浪聚合 cache/bars 行。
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
            # F: 非官方日线（sina 聚合 / 无 src）不是结算权威 → 不校正
            import market as M2
            SF, SG = "sh600005", "sh600006"
            feed2 = {SF: _bars(20.15, 50.0), SG: _bars(20.15, 50.0)}
            daily2 = {SF: {DAY: {"close": 20.50, "volume": 9000.0, "src": "sina"}},
                      SG: {DAY: {"close": 20.50, "volume": 9000.0}}}
            MIN.fetch_minutes = lambda sym, date, **kw: (feed2[sym], "sina", None)
            out2, meta2 = MIN.refresh_close_minutes(sorted(feed2), DAY, daily_map=daily2)
            assert set(meta2["corrections"]) == set(), meta2["corrections"]
            for s2 in feed2:
                d2 = json.loads(Path(f"{td}/cache/minute/{DAY}/{s2}.json").read_text())
                assert d2["bars"][-1]["close"] == 20.15 and d2["bars"][-1]["volume"] == 50.0, d2["bars"][-1]
                assert d2.get("close_correction") is None and d2["close_confirmed_at"]
                assert out2[s2]["close"] == 20.15
            assert meta2.get("non_official_ignored", {}).get(SF) == "sina", meta2
            # official src=mkt/d093 时照旧校正
            daily3 = {SF: {DAY: {"close": 20.50, "volume": 9000.0, "src": "d093"}}}
            out3, meta3 = MIN.refresh_close_minutes([SF], DAY, daily_map=daily3)
            assert out3[SF]["close"] == 20.50 and SF in meta3["corrections"], meta3

            # H: validate 跳过非官方日线行
            M2.save_local_bars(SF, {DAY: {"ts": DAY, "open": 20.0, "high": 20.2, "low": 20.0,
                                         "close": 20.15, "volume": 300.0, "src": "sina"}})
            M2._BARS_MEM.clear(); M2._BARS_STAT.clear()
            v3 = MIN.validate_against_daily(DAY, [SF])
            assert v3.get("skipped_non_official") == 1 and v3["checked"] == 0, v3
        finally:
            C.BASE = old_base
            MIN.fetch_minutes = old_fetch
        # G: prime_confirmed_close_marks 只认官方日线（sina 聚合行不得拉回 marks）
        case_prime_official_only()
        # I: 端到端自指复现
        case_e2e_selfref()
        # J: allow_sina_fill=False 只禁尾部当日
        case_allow_sina_fill_tail_only()
    print(json.dumps({"ok": True, "case": "close_align",
                      "checks": ["half_tick_1tick_aligned", "volume_auction_aligned",
                                 "range_expanded", "volume_not_shrunk", "validate_same_rule",
                                 "non_official_not_authoritative", "prime_official_only",
                                 "e2e_selfref_guarded", "allow_sina_fill_tail_only"]},
                     ensure_ascii=False))


def case_prime_official_only():
    """G: prime_confirmed_close_marks 对 sina 聚合当日行不动 marks；官方 mkt 行才校正。"""
    import tempfile as _tf
    import common as C2
    import core as K
    import market as M2
    SYM, DAY2 = "sh600007", "2099-01-08"
    with _tf.TemporaryDirectory(prefix="close-align-prime-") as td:
        old = (C2.BASE, K.STATE_DIR, K.LEDGERS_DIR, K.REGISTRY_P, K.INTRADAY_STATUS_P)
        cache = dict(K._ENG_CACHE)
        try:
            C2.get_engine_cls()  # 换 BASE 之前先加载 engine 模块
            C2.BASE = td
            K.STATE_DIR = td + "/state"
            K.LEDGERS_DIR = K.STATE_DIR + "/ledgers"
            K.REGISTRY_P = K.STATE_DIR + "/registry.json"
            K.INTRADAY_STATUS_P = K.STATE_DIR + "/intraday_status.json"
            os.makedirs(K.LEDGERS_DIR)
            os.makedirs(f"{td}/cache/minute/{DAY2}", exist_ok=True)
            K._ENG_CACHE.clear()
            C2.atomic_write_json(K.REGISTRY_P, {})
            cfg = C2.load_config()
            cfg["mother"]["cash_initial"] = 1_000_000.0
            e = K.get_engine("mother", "mother", cfg)
            e.bars = {SYM: {"symbol": SYM, "ts": DAY2 + "T15:05:00", "open": 11.5,
                            "high": 11.6, "low": 11.5, "close": 11.58, "volume": 4e6}}
            e.marks = {SYM: 11.58}
            e.pos = {SYM: {"qty": 1000, "avail": 0, "last_price": 11.58}}
            e.trading_day = DAY2
            e._day_closed = DAY2
            # 15:05 ensure_bars 写下的新浪聚合（未确认，旧末根 11.53）
            M2.save_local_bars(SYM, {DAY2: {"ts": DAY2, "open": 11.5, "high": 11.6, "low": 11.5,
                                            "close": 11.53, "volume": 8e6, "src": "sina",
                                            "aggregate_quality": "unconfirmed_15:00"}})
            M2._BARS_MEM.clear(); M2._BARS_STAT.clear()
            C2.atomic_write_json(f"{td}/cache/minute/{DAY2}/{SYM}.json",
                                 {"symbol": SYM, "date": DAY2, "scale": 5, "source": "sina",
                                  "close_confirmed_at": DAY2 + "T15:05:02+08:00",
                                  "bars": [{"ts": DAY2 + "T15:00:00", "open": 11.5, "high": 11.6,
                                            "low": 11.5, "close": 11.58, "volume": 4e6}]})
            n = K.prime_confirmed_close_marks(e, DAY2, cfg)
            assert n == 0 and abs(e.marks[SYM] - 11.58) < 1e-9, (n, e.marks)
            assert abs(e.bars[SYM]["close"] - 11.58) < 1e-9, e.bars[SYM]
            # 官方 mkt 行到位后才校
            M2.save_local_bars(SYM, {DAY2: {"ts": DAY2, "open": 11.5, "high": 11.62, "low": 11.5,
                                            "close": 11.60, "volume": 8e6, "src": "mkt"}})
            M2._BARS_MEM.clear(); M2._BARS_STAT.clear()
            n2 = K.prime_confirmed_close_marks(e, DAY2, cfg)
            assert n2 == 1 and abs(e.bars[SYM]["close"] - 11.60) < 1e-9, (n2, e.bars[SYM])
            e.db.close()
        finally:
            C2.BASE, K.STATE_DIR, K.LEDGERS_DIR, K.REGISTRY_P, K.INTRADAY_STATUS_P = old
            K._ENG_CACHE.clear(); K._ENG_CACHE.update(cache)
            M2._BARS_MEM.clear(); M2._BARS_STAT.clear()


def case_e2e_selfref():
    """I: 端到端——15:05 官方日线未入库时，快照 mark == 15:05 重抓真值（不反向校回旧值）。"""
    import tempfile as _tf
    import common as C2
    import core as K
    import market as M2
    D, PREV, S = "2099-01-05", "2099-01-02", "sh600000"
    STALE, TRUTH = 11.53, 11.58

    def mbar(ts, o, h, l, c, v):
        return {"ts": f"{D}T{ts}", "open": o, "high": h, "low": l, "close": c, "volume": v}

    with _tf.TemporaryDirectory(prefix="close-align-e2e-") as td:
        old = (C2.BASE, K.STATE_DIR, K.LEDGERS_DIR, K.REGISTRY_P, K.INTRADAY_STATUS_P,
               M2.fetch_remote_pair, MIN.fetch_minutes, dict(K._ENG_CACHE))
        mem = (dict(M2._FETCHED_TAIL), dict(M2._LAST_FETCH), dict(M2._BARS_MEM))
        try:
            C2.get_engine_cls()
            C2.BASE = td
            for sub in ("state", "state/ledgers", f"cache/minute/{D}", "cache/bars",
                        "cache/actions", "cache/val", "reports", "web", "ops", "data_plane"):
                os.makedirs(f"{td}/{sub}", exist_ok=True)
            K.STATE_DIR = td + "/state"; K.LEDGERS_DIR = td + "/state/ledgers"
            K.REGISTRY_P = td + "/state/registry.json"
            K.INTRADAY_STATUS_P = td + "/state/intraday_status.json"
            K._ENG_CACHE.clear()
            M2._FETCHED_TAIL.clear(); M2._LAST_FETCH.clear(); M2._BARS_MEM.clear()
            C2.atomic_write_json(K.REGISTRY_P, {})
            cfg = C2.load_config()
            cfg["execution"]["mode"] = "intraday"
            cfg["execution"]["close_confirm_hms"] = "15:05:00"
            cfg["mother"]["cash_initial"] = 1_000_000
            cfg["engine_common"]["max_single_weight"] = 0.95
            M2.save_local_bars(S, {PREV: {"ts": PREV, "open": 11.4, "high": 11.5, "low": 11.3,
                                          "close": 11.45, "volume": 90_000_000, "prev_close": 11.36,
                                          "src": "mkt", "sources": {"price": "mkt", "volume": "mkt"}}})
            stale = [mbar("14:50:00", 11.55, 11.6, 11.5, 11.55, 3e6),
                     mbar("14:55:00", 11.55, 11.6, 11.5, 11.55, 3e6),
                     mbar("15:00:00", 11.56, 11.6, 11.5, STALE, 2e6)]
            C2.atomic_write_json(f"{td}/cache/minute/{D}/{S}.json",
                                 {"symbol": S, "date": D, "scale": 5, "source": "sina",
                                  "fetched_at": D + "T15:00:27+08:00", "bars": stale})
            e = K.get_engine("mother", "mother", cfg)
            e.bars[S] = {"symbol": S, "ts": PREV, "open": 11.4, "high": 11.5, "low": 11.3,
                         "close": 11.45, "volume": 1, "prev_close": 11.36}
            e.prev_close[S] = 11.45; e.trading_day = PREV
            e.pos[S] = {"qty": 10000, "avail": 10000, "last_price": 11.45, "sector": None}
            e.marks[S] = 11.45; e.cash = 1_000_000 - 10000 * 11.45
            r = e.submit_target({"strategy_version": "a22e2e", "reason": "A22 自指端到端",
                                 "targets": [{"symbol": S, "weight": 0.95, "declare": True}]})
            assert r["ok"], r
            p = K.get_prog(e); p.update(last_decided_asof=PREV, last_bar_date=PREV, intraday_fills=0)
            K.set_prog(e, p)
            # 15:05 时 mkt/d093 当日日线尚未入库（12-31 实测 16:25/16:32 才到）
            M2.fetch_remote_pair = lambda *a, **k: (
                {}, {"selected": "none", "errors": {}, "dates": {"d093": [], "mkt": []}},
                {"d093": {}, "mkt": {}})
            fresh = [dict(x) for x in stale]
            fresh[-1] = mbar("15:00:00", 11.56, 11.62, 11.5, TRUTH, 4_100_000)
            # 15:00 tick 因 need_min_ts 命中缓存不联网；fetch_minutes 只会被 15:05 的
            # refresh_close_minutes 调用 → 一律返回 15:05 重抓的真值（不依赖挂钟时刻）。
            MIN.fetch_minutes = lambda sym, date, **k: (fresh, "sina", None)
            K.intraday_run_once(date=D, now=C2.get_parse_cn_ts()(D + "T15:00:05"), cfg=cfg,
                                minutes_override=None, engines_filter=["mother"], write_status=False)
            K.intraday_run_once(date=D, now=C2.get_parse_cn_ts()(D + "T15:05:05"), cfg=cfg,
                                minutes_override=None, engines_filter=["mother"], write_status=False)
            snap = e.db.execute("select payload from events where type='DAY_SNAPSHOT' "
                                "and json_extract(payload,'$.ts') like ?", (D + "%",)).fetchone()
            assert snap, "缺少 DAY_SNAPSHOT"
            sp = json.loads(snap[0])
            mark = (sp.get("positions") or [{}])[0].get("last")
            doc = json.loads(Path(f"{td}/cache/minute/{D}/{S}.json").read_text())
            daily = json.loads(Path(f"{td}/cache/bars/{S}.json").read_text())["bars"].get(D)
            assert abs(mark - TRUTH) < 1e-9, (mark, sp)
            assert doc["bars"][-1]["close"] == TRUTH and doc.get("close_correction") is None, doc
            assert doc.get("close_confirmed_at"), doc
            summ = json.loads(Path(f"{td}/state/close_confirmation_{D}.json").read_text())
            assert summ["n_confirmed"] == 1 and summ["n_corrected"] == 0, summ
            assert summ["self_referential"] is False and summ["volume_aligned"] == 0, summ
            # 15:05 不得把确认前的旧末根聚合成 cache/bars 当日行（自指来源）
            assert daily is None, daily
            # 后续 prime 不得把 marks 拉回旧值
            _n = K.prime_confirmed_close_marks(e, D, cfg)
            assert _n == 0 and abs(e.bars[S]["close"] - TRUTH) < 1e-9, (_n, e.bars.get(S))
            assert abs(float(e.marks.get(S) or 0.0) - STALE) > 1e-9, e.marks
            e.db.close()
        finally:
            (C2.BASE, K.STATE_DIR, K.LEDGERS_DIR, K.REGISTRY_P, K.INTRADAY_STATUS_P,
             M2.fetch_remote_pair, MIN.fetch_minutes, cache) = old
            K._ENG_CACHE.clear(); K._ENG_CACHE.update(cache)
            M2._FETCHED_TAIL.clear(); M2._FETCHED_TAIL.update(mem[0])
            M2._LAST_FETCH.clear(); M2._LAST_FETCH.update(mem[1])
            M2._BARS_MEM.clear(); M2._BARS_MEM.update(mem[2])


def case_allow_sina_fill_tail_only():
    """J: allow_sina_fill=False 不构造尾部新浪兜底行（自指来源）；默认 True 仍按 A24 补且带未确认标记。"""
    import tempfile as _tf
    import common as C2
    import market as M2
    SYM, END = "sh600008", "2099-01-09"
    cfg = {"data": {"history_start": "2099-01-01", "fetch_workers": 1,
                    "fetch_timeout_s": 0.01, "parallel_history_refresh": True}}
    old = (C2.BASE, M2.fetch_remote_pair, dict(M2._FETCHED_TAIL), dict(M2._LAST_FETCH))
    with _tf.TemporaryDirectory(prefix="close-align-tailonly-") as td:
        try:
            C2.BASE = td
            for sub in ("cache/bars", "cache/minute", "state"):
                os.makedirs(f"{td}/{sub}", exist_ok=True)
            C2.atomic_write_json(f"{td}/cache/minute/{END}/{SYM}.json",
                                 {"symbol": SYM, "date": END, "scale": 5, "source": "sina",
                                  "bars": [{"ts": END + "T10:00:00", "open": 10.0, "high": 10.2,
                                            "low": 9.9, "close": 10.1, "volume": 100.0},
                                           {"ts": END + "T15:00:00", "open": 10.1, "high": 10.3,
                                            "low": 10.0, "close": 10.2, "volume": 200.0}]})
            M2._FETCHED_TAIL.clear(); M2._LAST_FETCH.clear()
            M2.fetch_remote_pair = lambda *a, **k: (
                {}, {"selected": "none", "errors": {}, "dates": {"d093": [], "mkt": []}},
                {"d093": {}, "mkt": {}})
            flog = {}
            _, local = M2._update_one_symbol(SYM, "2099-01-06", END, cfg, force=True,
                                             fetch_log=flog, allow_sina_fill=False)
            assert END not in local, local.get(END)
            # 官方未到的探测不写 flog、不占 _FETCHED_TAIL（不挡后续 ensure_bars 补取）
            assert SYM not in flog, flog.get(SYM)
            assert (SYM, END) not in M2._FETCHED_TAIL
            # 后续正常 ensure_bars（allow_sina_fill=True）仍能补取当日行
            flog_x = {}
            _, local_x = M2._update_one_symbol(SYM, "2099-01-06", END, cfg, force=False,
                                               fetch_log=flog_x)
            assert END in local_x and local_x[END]["src"] == "sina", local_x.get(END)
            assert local_x[END]["aggregate_quality"] == "unconfirmed_15:00", local_x[END]
            assert flog_x[SYM]["sina_fills"] == [END], flog_x[SYM]
        finally:
            C2.BASE, M2.fetch_remote_pair, tail, last = old
            M2._FETCHED_TAIL.clear(); M2._FETCHED_TAIL.update(tail)
            M2._LAST_FETCH.clear(); M2._LAST_FETCH.update(last)
            M2._BARS_MEM.clear(); M2._BARS_STAT.clear()

if __name__ == "__main__":
    main()
