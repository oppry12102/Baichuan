#!/usr/bin/env python3
"""三源就绪/对账/缓存/分钟补缺隔离回归；无网络、无生产写入。"""
import copy
import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "src"))
import common as C  # noqa: E402
import market as M  # noqa: E402
import minute as MIN  # noqa: E402

D = "2026-12-31"
SYMS = ["sh000300"] + [f"sh6000{i:02d}" for i in range(1, 51)]
CFG = {
    "universe": {"index_symbol": "sh000300", "extra_universe_symbols": []},
    "data": {"history_start": "2017-01-01", "fetch_workers": 8,
             "fetch_timeout_s": 0.01, "readiness": {
                 "coverage_min": .98, "sina_reference_min": .90,
                 "price_rel_tolerance": .005, "price_abs_floor": .02,
                 "volume_rel_tolerance": .10, "divergence_ratio_max": .02,
                 "retry_seconds": 300}},
    "schedule": {"eod_ready_hms": "15:30:00"},
}


def bar(day=D, close=100, volume=10000):
    return {"ts": day, "open": close, "high": close, "low": close,
            "close": close, "volume": volume, "prev_close": close - 1,
            "amount": close * volume}


def fake_fast(syms=SYMS, bad=None):
    bad = set(bad or [])
    def fetch(sym, start, end, cfg=None, timeout=0, include_d093=True):
        assert not include_d093, "mkt fast path must not wait on d093"
        raw = {"mkt": {}, "d093": {}}
        if sym not in bad:
            raw["mkt"][end] = bar(end)
        return ({end: dict(raw["mkt"][end], src="mkt")} if raw["mkt"] else {},
                {"selected": "mkt" if raw["mkt"] else "none", "errors": {}}, raw)
    return fetch


def observations(n=50):
    out = {}
    for s in SYMS:
        out[s] = {src: {D: bar()} for src in ("mkt", "d093", "sina")}
    return out


def main():
    old_base = C.BASE
    old_now, old_today = C.now_bj, C.today_bj
    old = {name: getattr(M, name) for name in (
        "all_universe_symbols", "fetch_remote_pair", "sina_daily_from_minutes",
        "mkt_ready_probe", "latest_index_info", "assess_ready_source")}
    try:
        with tempfile.TemporaryDirectory(prefix="stock-live-three-sources-") as td:
            C.BASE = td
            os.makedirs(Path(td) / "state")
            os.makedirs(Path(td) / "cache/bars")
            os.makedirs(Path(td) / f"cache/minute/{D}")
            M._BARS_MEM.clear(); M._BARS_STAT.clear(); M._LAST_FETCH.clear()
            M.all_universe_symbols = lambda asof, cfg=None: list(SYMS)
            M.sina_daily_from_minutes = lambda sym, day: dict(bar(day), src="sina")

            # R1 全源一致：三对 pair 都检查，mkt 覆盖与对账通过。
            r = M.reconcile_three_sources(D, SYMS, observations(), CFG)
            assert r["coverage"] == {"mkt": 1, "d093": 1, "sina": 1}
            assert r["source_reconciliation"]["mkt"]["ok"]
            assert r["source_reconciliation"]["d093"]["ok"]
            assert r["divergence_count"] == 0 and r["pair_compared"]["mkt:d093"] == len(SYMS)

            # R2 超阈分歧不静默：即便 mkt:d093 自身一致，和新浪不一致也会失败。
            obs = observations()
            for s in SYMS[1:3]:
                obs[s]["mkt"][D]["close"] = 110
                obs[s]["d093"][D]["close"] = 110
            r = M.reconcile_three_sources(D, SYMS, obs, CFG)
            assert not r["source_reconciliation"]["mkt"]["ok"]
            assert r["divergence_count"] >= 4
            assert any(x["pair"] == "mkt:sina" for x in r["divergences"])

            # R3 低价余量与成交量阈值边界。
            obs = observations()
            obs[SYMS[0]]["mkt"][D].update(close=2.02, volume=11000)
            obs[SYMS[0]]["d093"][D].update(close=2, volume=10000)
            obs[SYMS[0]]["sina"][D].update(close=2, volume=10000)
            r = M.reconcile_three_sources(D, SYMS, obs, CFG)
            assert r["source_reconciliation"]["mkt"]["ok"], r["divergences"]
            obs[SYMS[0]]["mkt"][D]["close"] = 2.03
            r = M.reconcile_three_sources(D, SYMS, obs, CFG)
            assert r["divergence_count"] == 2 and r["divergences"][0]["field"] == "close"

            # R4 mkt 快路：不调用 d093，来源逐根标注，健康报告落盘。
            M.fetch_remote_pair = fake_fast()
            ok, info = M.assess_ready_source("mkt", D, CFG)
            assert ok and info["readiness"]["audit_pending"] == ["d093"]
            report = json.load(open(Path(td) / "state/sources_health.json"))
            assert report["ready_asof"] == D and report["sources"]["mkt"]["coverage"] == 1
            assert report["sources"]["mkt"]["eod_batch_at"] is None
            assert all(b["src"] == "mkt" for b in M.load_local_bars(SYMS[1]).values())

            # R5 mkt 缺一只时 50 中 49 = 98%，可过；缺两只 96%，不可过。
            # 清掉当日缓存，强制按远端观测，避免本地凭据掩盖缺失。
            for missing, expected in [([SYMS[-1]], True), (SYMS[-2:], False)]:
                for s in SYMS:
                    M.save_local_bars(s, {})
                M.fetch_remote_pair = fake_fast(bad=missing)
                ok, _ = M.assess_ready_source("mkt", D, CFG)
                assert ok == expected, (missing, ok)

            # R6 缓存合并规则：当日 mkt、历史 d093、只有新浪则补缺。
            today = {"mkt": {D: bar(D, 101)}, "d093": {D: bar(D, 999), "2026-12-30": bar("2026-12-30", 98)}}
            merged = M._merge_source_maps(today["mkt"], today["d093"], "mkt", "d093", D)
            assert merged[D]["close"] == 101 and merged[D]["src"] == "mkt"
            assert merged["2026-12-30"]["src"] == "d093"
            assert merged[D]["sources"] == {"price": "mkt", "volume": "mkt"}

            # R7 完整就绪缓存可被 complete_asof 复用，且跨午夜不套今日 ready 布尔。
            M.mkt_ready_probe = lambda cfg=None: {"ready": False, "today_bj": "2027-01-01"}
            M.latest_index_info = lambda cfg=None, quick_probe=None: {
                "dates": [D], "bars": {D: bar()}, "source": "mkt"}
            M.assess_ready_source = lambda source, day, cfg=None, probe=None: (
                True, {"dates": [day], "bars": {day: bar()}, "source": source,
                       "readiness": {"ready_asof": day}})
            C.now_bj = lambda: datetime.fromisoformat("2027-01-01T01:00:00+08:00")
            C.today_bj = lambda: "2027-01-01"
            asof, _ = M.complete_asof(CFG)
            assert asof == D

            # R8 新浪末根必须恰为 15:00，分钟 mkt 只补缺槽、不覆盖新浪。
            M.sina_daily_from_minutes = old["sina_daily_from_minutes"]
            doc = {"bars": [{"ts": D + "T14:55:00", "open": 1, "high": 2, "low": 1,
                              "close": 2, "volume": 10}]}
            C.atomic_write_json(str(Path(td) / f"cache/minute/{D}/sh600001.json"), doc)
            assert M.sina_daily_from_minutes("sh600001", D) is None
            doc["bars"].append({"ts": D + "T15:00:00", "open": 2, "high": 3,
                                "low": 2, "close": 3, "volume": 20})
            C.atomic_write_json(str(Path(td) / f"cache/minute/{D}/sh600001.json"), doc)
            sd = M.sina_daily_from_minutes("sh600001", D)
            assert sd["close"] == 3 and sd["volume"] == 30 and sd["src"] == "sina"
            sina = [{"ts": D + "T14:55:00", "close": 2}]
            mkt = [{"ts": D + "T14:55:00", "close": 999},
                   {"ts": D + "T15:00:00", "close": 3}]
            bars, filled = MIN._merge_sina_mkt(sina, mkt)
            assert bars[0]["close"] == 2 and bars[0]["src"] == "sina"
            assert bars[1]["src"] == "mkt" and filled == [D + "T15:00:00"]
            pool = MIN._parse_mkt_pool({"rows": [{"sym": "000300.SH", "intervals": {
                "5": {"last_ts": D + " 15:00"}}}]}, D, 5)
            assert pool == {"sh000300"}, pool

            print(json.dumps({"ok": True, "network_access": False, "cases": 8,
                              "symbols": len(SYMS), "coverage_gate": .98,
                              "price_gate": .005, "volume_gate": .10}, ensure_ascii=False))
    finally:
        C.BASE = old_base
        C.now_bj, C.today_bj = old_now, old_today
        for name, value in old.items():
            setattr(M, name, value)
        M._BARS_MEM.clear(); M._BARS_STAT.clear(); M._LAST_FETCH.clear()


if __name__ == "__main__":
    main()
