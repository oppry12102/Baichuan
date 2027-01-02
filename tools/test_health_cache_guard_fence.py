#!/usr/bin/env python3
"""W8：health.cache_guard 并发覆盖写栅栏（a1de #6357 B，2027-01-02）。

缺陷：assess_ready_source / refresh_source_audit 在函数开头读 health 快照 old，report 的
cache_guard=old.get("cache_guard")，末尾 write_sources_health 整份覆盖 latest。同进程另一线程
（第二个 assess / settle 的 ensure_bars → _sync_health_from_events）在「读完 old」与「写回」之间
同步了 same_value_source_changes_total / last_events → 被抹回旧值。
修法：write_sources_health(report, keep_disk_cache_guard=True)：锁内读磁盘最新 cache_guard 替换。

编排（确定性，按 fetch 调用序卡 T1，不靠 sleep/线程 ident）：
  T1 = assess('d093')，在自己的 fetch 里卡住（此时已读完 old）；
  T2 = assess('d093') 跑完整（同值换源 → cache_guard.same_value_source_changes_total=1）；
  放行 T1 → latest 的 cache_guard 必须仍是 1。
tempdir 隔离；mock fetch_remote_pair，不触网；不改 C.BASE 之外任何生产文件。
"""
import json, os, sys, tempfile, threading

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(BASE, "src"))
import common as C  # noqa: E402
import market as M  # noqa: E402

D = "2099-01-20"
SYM = "sh600001"
CFG = {"universe": {"index_symbol": "sh000300", "extra_universe_symbols": []},
       "data": {"history_start": "2099-01-01", "fetch_workers": 1, "fetch_timeout_s": 0.01,
                "parallel_history_refresh": True,
                "readiness": {"coverage_min": 0.98, "sina_reference_min": 0.0,
                              "price_rel_tolerance": 0.005, "price_abs_floor": 0.02,
                              "volume_rel_tolerance": 0.10, "divergence_ratio_max": 0.02,
                              "retry_seconds": 300}},
       "schedule": {"eod_ready_hms": "15:30:00"}}


def _daily(day, close, src):
    return {"ts": day, "open": close, "high": close, "low": close, "close": close,
            "volume": 1000.0, "prev_close": close, "amount": None, "src": src}


def _run(concurrent):
    with tempfile.TemporaryDirectory(prefix="sl-guard-fence-") as td:
        old_base = C.BASE
        C.BASE = td
        try:
            os.makedirs(os.path.join(td, "cache", "bars"), exist_ok=True)
            os.makedirs(os.path.join(td, "state"), exist_ok=True)
            for k in ("_BARS_MEM", "_BARS_STAT", "_LAST_FETCH", "_FETCHED_TAIL"):
                getattr(M, k).clear()
            old_univ, old_sina, old_fetch = M.all_universe_symbols, M.sina_daily_from_minutes, M.fetch_remote_pair
            M.all_universe_symbols = lambda asof, cfg=None: [SYM]
            M.sina_daily_from_minutes = lambda sym, day: None
            M.save_local_bars(SYM, {D: _daily(D, 10.0, "d093")})
            M.save_local_bars("sh000300", {})
            in_fetch = threading.Event()
            release = threading.Event()
            fetch_seq = [0]

            def fetch(sym, start, end, cfg=None, timeout=0, include_d093=True):
                # assess 用自己的 ThreadPoolExecutor 取数（池线程 ident ≠ 调用线程）→ 不能按线程 ident 卡。
                # 改按调用序：T2 在 in_fetch 置位之后才 start，所以**第一次 fetch 调用必属 T1**；
                # fetch_workers=1 → 卡住第一个就把 T1 整个 assess 卡在「已读完 old、未写回」。
                fetch_seq[0] += 1
                n = fetch_seq[0]
                if concurrent and n == 1:
                    in_fetch.set()
                    release.wait(30)
                b = _daily(D, 10.0, "mkt")      # 同值 mkt → same_value_source_change
                return ({D: b}, {"selected": "mkt", "errors": {}}, {"mkt": {D: b}, "d093": {}})
            M.fetch_remote_pair = fetch
            errs = []

            def worker():
                try:
                    M.assess_ready_source("d093", D, CFG)
                except Exception as e:  # noqa: BLE001
                    errs.append(repr(e))

            if not concurrent:
                worker(); worker()
            else:
                t1 = threading.Thread(target=worker); t1.start()
                # 等到 T1 卡进 fetch（它已读完 old 快照）或 T1 已结束（编排失败）
                while not in_fetch.wait(0.05):
                    if not t1.is_alive():
                        break
                assert in_fetch.is_set(), "T1 没卡进 fetch：编排失效（不能把串行当并发）"
                t2 = threading.Thread(target=worker); t2.start(); t2.join()
                mid = json.load(open(os.path.join(td, "state", "sources_health.json"), encoding="utf-8"))
                mid_total = (mid.get("cache_guard") or {}).get("same_value_source_changes_total")
                release.set(); t1.join()
                assert mid_total == 1, ("T2 跑完后磁盘应为 1", mid_total)
            hp = os.path.join(td, "state", "sources_health.json")
            g = (json.load(open(hp, encoding="utf-8")).get("cache_guard") or {})
            return {"errs": errs, "same_value_total": g.get("same_value_source_changes_total"),
                    "last_sync_at": g.get("last_sync_at"),
                    "last_events_n": len(g.get("last_events") or [])}
        finally:
            C.BASE = old_base
            M.all_universe_symbols, M.sina_daily_from_minutes, M.fetch_remote_pair = old_univ, old_sina, old_fetch


def test_fence():
    s = _run(False)
    assert not s["errs"] and s["same_value_total"] == 1 and s["last_events_n"] == 1, s
    c = _run(True)
    assert not c["errs"], c
    assert c["same_value_total"] == 1, ("并发覆盖写把 cache_guard 抹回旧值", c)
    assert c["last_events_n"] == 1 and c["last_sync_at"], c
    print("W8 ok: serial=1 concurrent=1")


def test_fence_has_teeth():
    """变异对照：关掉栅栏（两处调用退回 keep_disk_cache_guard=False）→ 并发路径必须回到 null。"""
    orig = M.write_sources_health

    def no_fence(report, keep_disk_cache_guard=False):
        return orig(report, keep_disk_cache_guard=False)
    M.write_sources_health = no_fence
    try:
        c = _run(True)
    finally:
        M.write_sources_health = orig
    assert not c["errs"], c
    assert c["same_value_total"] is None, ("关掉栅栏仍为 1 → 测试无分辨力", c)
    print("W8 teeth ok: no-fence concurrent=null")


if __name__ == "__main__":
    test_fence()
    test_fence_has_teeth()
    print("ALL OK")
