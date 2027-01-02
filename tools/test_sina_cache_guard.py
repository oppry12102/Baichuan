#!/usr/bin/env python3
"""A24：新浪补缺不得覆盖官方日线；所有步骤仅在临时目录，无网络/生产写入。"""
import json
import os
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "src"))
import common as C  # noqa: E402
import market as M  # noqa: E402

DAY, PREV, SYM = "2026-12-31", "2026-12-30", "sh600519"
CFG = {"data": {"history_start": "2017-01-01", "fetch_workers": 2,
                "fetch_timeout_s": 0.01, "parallel_history_refresh": True}}


def daily(day, close, volume, src):
    return {"ts": day, "open": close, "high": close, "low": close,
            "close": close, "volume": volume, "prev_close": close,
            "amount": close * volume, "src": src,
            "sources": {"price": src, "volume": src}}


def minute_doc(confirmed=False):
    doc = {"symbol": SYM, "date": DAY, "scale": 5, "source": "sina",
           "fetched_at": DAY + "T15:00:19+08:00",
           "bars": [{"ts": DAY + "T15:00:00", "open": 1573.37, "high": 1573.38,
                     "low": 1568.6, "close": 1571.0, "volume": 64426.0}]}
    if confirmed:
        doc["close_confirmed_at"] = DAY + "T15:05:01+08:00"
        doc["close_source"] = "sina"
    return doc


def main():
    old_base, old_pair = C.BASE, M.fetch_remote_pair
    try:
        with tempfile.TemporaryDirectory(prefix="stock-live-sina-guard-") as td:
            C.BASE = td
            os.makedirs(Path(td) / "cache/bars")
            os.makedirs(Path(td) / f"cache/minute/{DAY}")
            os.makedirs(Path(td) / "state")
            M._BARS_MEM.clear(); M._BARS_STAT.clear(); M._LAST_FETCH.clear()
            M._FETCHED_TAIL.clear()
            M.save_local_bars(SYM, {PREV: daily(PREV, 1568, 4165456, "d093"),
                                    DAY: daily(DAY, 1568, 2882499, "mkt")})
            C.atomic_write_json(str(Path(td) / f"cache/minute/{DAY}/{SYM}.json"), minute_doc())
            C.atomic_write_json(str(Path(td) / "state/sources_health.json"), {
                "date": DAY, "ready": True, "ready_asof": DAY,
                "selected_sources": {SYM: {PREV: "d093", DAY: "mkt"}}})

            # 原始事故：mkt 超时且 d093 只到昨日；不得调用新浪覆盖官方当日值。
            calls = []
            def missing_tail(sym, start, end, cfg=None, timeout=20, include_d093=True):
                calls.append((sym, end))
                return ({PREV: daily(PREV, 1568, 4165456, "d093")},
                        {"selected": "d093", "errors": {"mkt": "timeout"}},
                        {"mkt": {}, "d093": {PREV: daily(PREV, 1568, 4165456, "d093")}})
            M.fetch_remote_pair = missing_tail
            flog = {}
            _, local = M._update_one_symbol(SYM, "2026-12-19", DAY, CFG, force=True,
                                            fetch_log=flog)
            assert local[DAY]["src"] == "mkt" and local[DAY]["close"] == 1568
            assert local[DAY]["volume"] == 2882499 and not local[DAY].get("source_upgraded")
            disk = M.load_local_bars(SYM, use_mem=False)[DAY]
            assert disk["src"] == "mkt" and disk["close"] == 1568
            log = flog[SYM]
            assert log["cache_sources"] == {PREV: "d093"} and log["sina_fills"] == []
            assert log["cache_sources_delta"][DAY] == {
                "from": "mkt", "to": "mkt", "kind": "protected_official"}

            # 写入合并函数本身也设防，堵住后续调用入口绕过补缺前置判断。
            blocked = M._merge_cache_bar(local, DAY, daily(DAY, 1571, 64426, "sina"))
            assert blocked["kind"] == "blocked_downgrade" and local[DAY]["close"] == 1568

            # 删除真缺口后允许新浪补入，但必须显式标记「未确认」和补缺原因。
            local = M.load_local_bars(SYM)
            del local[DAY]
            M.save_local_bars(SYM, local)
            M._FETCHED_TAIL.clear()
            flog = {}
            _, local = M._update_one_symbol(SYM, "2026-12-19", DAY, CFG, force=True,
                                            fetch_log=flog)
            filled = local[DAY]
            assert filled["src"] == "sina" and filled["close"] == 1571
            assert filled["aggregate_quality"] == "unconfirmed_15:00"
            assert filled["close_confirmed_at"] is None and filled["close_correction"] is None
            assert filled["cache_fill_reason"] == "local_mkt_d093_missing"
            assert filled["fallback_reason"] == "sina_15:00_unconfirmed"
            log = flog[SYM]
            assert log["cache_sources"][DAY] == "sina" and log["sina_fills"] == [DAY]
            assert log["cache_sources_delta"][DAY]["kind"] == "fill"

            # mkt 恢复：允许升级，bar/journal/fetch log/health 同时保留来源转换。
            def official_returns(sym, start, end, cfg=None, timeout=20, include_d093=True):
                b = daily(DAY, 1568, 2882499, "mkt")
                return ({DAY: b}, {"selected": "mkt", "errors": {}},
                        {"mkt": {DAY: b}, "d093": {}})
            M.fetch_remote_pair = official_returns
            M._FETCHED_TAIL.clear()
            M.ensure_bars([SYM], "2026-12-19", DAY, cfg=CFG, force=True)
            upgraded = M.load_local_bars(SYM, use_mem=False)[DAY]
            assert upgraded["src"] == "mkt" and upgraded["close"] == 1568
            up = upgraded["source_upgraded"]
            assert up["from"] == "sina" and up["to"] == "mkt"
            assert up["previous_close"] == 1571 and up["previous_volume"] == 64426
            # 同源重复刷新不得抹掉升级凭据。
            M._FETCHED_TAIL.clear()
            M.ensure_bars([SYM], "2026-12-19", DAY, cfg=CFG, force=True)
            again = M.load_local_bars(SYM, use_mem=False)[DAY]
            assert again["src"] == "mkt" and again["source_upgraded"] == up
            events = [json.loads(x) for x in open(Path(td) / "state/bar_source_events.jsonl")]
            assert any(x.get("kind") == "source_upgrade" and x.get("previous_close") == 1571
                       for x in events)
            M._record_cache_events([{"symbol": SYM, "day": DAY, "kind": "protected_official",
                                     "from_src": "mkt", "to_src": "mkt"}])
            protected_health = C.read_json(str(Path(td) / "state/sources_health.json"), {})
            assert protected_health["selected_sources"][SYM][DAY] == "mkt"
            assert protected_health["cache_guard"]["last_events"][-1]["kind"] == "protected_official"
            health = C.read_json(str(Path(td) / "state/sources_health.json"), {})
            assert health["selected_sources"][SYM][DAY] == "mkt"
            assert health["cache_guard"]["source_counts_on_health_date"] == {"mkt": 1}

            # tail_day 只在窗口终点=本地最新一天时成立：研究员回测窄窗口（end 早于本地最新日）
            # 的历史日不得被当作「尾部」走 d093→mkt 受控升级（2027-01-01 事故：175 条历史
            # source_upgrade + 326 根 bar 换源）。窗口终点早于 local max → 普通 source_change。
            hist_day = "2023-12-29"
            local = M.load_local_bars(SYM)
            local[hist_day] = dict(daily(hist_day, 6.62, 33801429.0, "d093"))
            M.save_local_bars(SYM, local)

            def hist_pair(sym, start, end, cfg=None, timeout=20, include_d093=True):
                b = daily(hist_day, 6.63, 33801429.0, "mkt")
                return ({hist_day: b}, {"selected": "mkt", "errors": {}},
                        {"mkt": {hist_day: b}, "d093": {}})
            M.fetch_remote_pair = hist_pair
            M._FETCHED_TAIL.clear()
            flog = {}
            _, local = M._update_one_symbol(SYM, "2017-01-01", hist_day, CFG, force=True,
                                            fetch_log=flog)
            hb = local[hist_day]
            assert hb["src"] == "mkt" and hb["close"] == 6.63, hb
            assert "source_upgraded" not in hb, "历史日被误当尾部走了受控升级"
            ev = [e for e in flog[SYM]["cache_changes"] if e.get("day") == hist_day]
            assert ev and ev[0]["kind"] == "source_change", ev
            # a1de mail#4497 F1：上面那组用的是**不同值**（6.63 vs 6.62）→ 走 source_change 分支，
            # 而 2027-01-01 事故的 175/175 条全是**同值** mkt↔d093 换源 → 走 same_vals 分支；
            # 只有同值用例才挡得住「历史日被误当 tail_day 走受控升级」的事故路径。
            local = M.load_local_bars(SYM)
            local[hist_day] = dict(daily(hist_day, 6.62, 33801429.0, "d093"))
            M.save_local_bars(SYM, local)
            def hist_pair_sameval(sym, start, end, cfg=None, timeout=20, include_d093=True):
                b = daily(hist_day, 6.62, 33801429.0, "mkt")   # 同值
                return ({hist_day: b}, {"selected": "mkt", "errors": {}},
                        {"mkt": {hist_day: b}, "d093": {}})
            M.fetch_remote_pair = hist_pair_sameval
            M._FETCHED_TAIL.clear(); flog = {}
            _, local = M._update_one_symbol(SYM, "2017-01-01", hist_day, CFG, force=True,
                                            fetch_log=flog)
            hb = local[hist_day]
            assert "source_upgraded" not in hb, "同值历史日被误当尾部走了受控升级（事故路径）"
            assert hb["src"] == "d093", hb   # 同值换源保留原 bar（不换源）
            ev = [e for e in flog[SYM]["cache_changes"] if e.get("day") == hist_day]
            assert ev and ev[0]["kind"] == "same_value_source_change", ev
            assert ev[0].get("same_value") is True, ev
            # 本地最新一天（= end）仍是升级：把 hist_day 当作本地最新
            M._BARS_MEM.clear(); M._BARS_STAT.clear()
            local = {hist_day: dict(daily(hist_day, 6.62, 33801429.0, "d093"))}
            M.save_local_bars(SYM, local)
            def hist_pair_same(sym, start, end, cfg=None, timeout=20, include_d093=True):
                b = daily(hist_day, 6.62, 33801429.0, "mkt")   # 同值才走 tail_day 受控升级
                return ({hist_day: b}, {"selected": "mkt", "errors": {}},
                        {"mkt": {hist_day: b}, "d093": {}})
            M.fetch_remote_pair = hist_pair_same
            M._FETCHED_TAIL.clear(); flog = {}
            _, local = M._update_one_symbol(SYM, "2017-01-01", hist_day, CFG, force=True,
                                            fetch_log=flog)
            assert (local[hist_day].get("source_upgraded") or {}).get("reason") == \
                "tail_day_source_preferred_upgrade", local[hist_day]
            # 还原成 DAY 场景（后续两条用例依赖）
            M._BARS_MEM.clear(); M._BARS_STAT.clear()
            M.save_local_bars(SYM, {PREV: daily(PREV, 1568, 4165456, "d093"),
                                    DAY: daily(DAY, 1568, 2882499, "mkt")})
            M.fetch_remote_pair = official_returns

            # 已做 A22 确认的聚合仍需保留元数据；mkt 再次瞬断也不得降级。
            C.atomic_write_json(str(Path(td) / f"cache/minute/{DAY}/{SYM}.json"),
                                minute_doc(confirmed=True))
            confirmed = M.sina_daily_from_minutes(SYM, DAY)
            assert confirmed["aggregate_quality"] == "close_confirmed"
            assert confirmed["close_confirmed_at"] == DAY + "T15:05:01+08:00"
            M.fetch_remote_pair = missing_tail
            M._FETCHED_TAIL.clear()
            _, local = M._update_one_symbol(SYM, "2026-12-19", DAY, CFG, force=True)
            assert local[DAY]["src"] == "mkt" and local[DAY]["close"] == 1568

            return {"ok": True, "network_access": False, "production_touched": False,
                    "cases": 5, "protected_official": local[DAY],
                    "journal_events": len(events), "upgrade": up}
    finally:
        C.BASE = old_base
        M.fetch_remote_pair = old_pair
        M._BARS_MEM.clear(); M._BARS_STAT.clear(); M._LAST_FETCH.clear()
        M._FETCHED_TAIL.clear()


if __name__ == "__main__":
    result = main()
    print(json.dumps(result, ensure_ascii=False, indent=2))
