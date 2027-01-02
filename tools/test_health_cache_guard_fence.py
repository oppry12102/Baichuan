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

W8b（a1de #6430 C）：refresh_source_audit 调用点的 keep_disk_cache_guard=True 此前无用例钉住
  （变异 A「调用点退回默认」37 例 0 红）。编排：C.read_json 包装器卡住 refresh 取数后的 health 读
  （读完、值未返回），T2 = _record_cache_events([same_value]) 把 total 0→1，放行 → latest 必须仍是 1。

W9（a1de #6430 B）：selected_sources 同病——栅栏只换 cache_guard，来源图仍整份盖回。编排：
  T1 = assess('mkt') 整批 mkt 超时（无事件），在写循环之后的第一次 sina_daily_from_minutes 调用卡住
  （merged 快照已定、report 未写）；T2 = ensure_bars([S2]) 真跑：S2 的 D_prev d093/10 → mkt/12
  （source_change）+ D fill → 磁盘 latest.selected_sources[S2] = {D_prev: mkt, D: mkt}；放行 T1 →
  final selected_sources[S2] 必须 == 磁盘 cache/bars（不是 T1 的旧快照 {D_prev: d093}），
  source_counts_on_health_date 必须是 {d093:1, mkt:1}（S1 仍 d093、S2 已 mkt）。

W11b（a1de #6664 复核补充，2027-01-03）：W11 的 health.date == report.date，钉不住「_hd 取 report.date 还是 latest.date」
  （变异 _hd=latest.date 12/12 全绿存活）。新交易日首触 assess（01-04：latest.date=12-31、report.date=01-04）两者不同：
  health 预置 date=D0、report.date=D → final counts 必须 == 在 D 日重算 {mkt: 2}，不是 D0 日的 {d093: 1}。

W11（a1de #6664 读法补充，2027-01-03）：write_sources_health 用 selected_sources_syms 重读后来源图收成
  syms 键集（池外旧键消失），但 source_counts_on_health_date 只在 _sync_health_from_events 按「事件时的
  键集」算、不随重算 → 同一份 health 里 counts 与 selected_sources 自相矛盾（要靠 last_sync_at vs
  updated_at 人脑分辨）。修：重读后按同一口径重算 counts。编排同 W10（T1 refresh 卡 health 读、T2 改 S1
  为 mkt），health 预置池外键 sh600999（D 日 d093）→ final counts 必须 == 按 final selected_sources
  在 health.date 重算（{mkt: 2}：S1 + 指数；池外键不计）。teeth：去掉重算 → final_counts 留旧值
  {mkt: 1, d093: 2}（含池外残留）且 != 由 final selected_sources 重算。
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

    def no_fence(report, keep_disk_cache_guard=False, **kw):
        # **kw：a1de #6430 提醒——定长签名会让任何给 write_sources_health 加 kwarg 的修法打红本用例。
        return orig(report, keep_disk_cache_guard=False, **kw)
    M.write_sources_health = no_fence
    try:
        c = _run(True)
    finally:
        M.write_sources_health = orig
    assert not c["errs"], c
    assert c["same_value_total"] is None, ("关掉栅栏仍为 1 → 测试无分辨力", c)
    print("W8 teeth ok: no-fence concurrent=null")


def _run_selected_sources_fence(patched_kw=True):
    """W9 编排（a1de probe_selected_sources_clobber 收编）。返回 (final, cache_s2, journal_kinds)。"""
    with tempfile.TemporaryDirectory(prefix="sl-sel-src-fence-") as td:
        old_base = C.BASE
        C.BASE = td
        try:
            os.makedirs(os.path.join(td, "cache", "bars"), exist_ok=True)
            os.makedirs(os.path.join(td, "state"), exist_ok=True)
            for k in ("_BARS_MEM", "_BARS_STAT", "_LAST_FETCH", "_FETCHED_TAIL"):
                getattr(M, k).clear()
            S1, S2 = "sh600001", "sh600002"
            DP = "2099-01-19"
            M.save_local_bars(S1, {D: _daily(D, 10.0, "d093")})
            M.save_local_bars(S2, {DP: _daily(DP, 10.0, "d093")})
            M.save_local_bars("sh000300", {})
            C.atomic_write_json(os.path.join(td, "state", "sources_health.json"),
                                {"version": 1, "date": D, "ready": True, "ready_asof": D, "ready_source": "mkt",
                                 "sources": {}, "reconciliation": {},
                                 "selected_sources": {S1: {D: "d093"}, S2: {DP: "d093"}},
                                 "cache_guard": {"same_value_source_changes_total": 0}})
            in_sina, release = threading.Event(), threading.Event()
            sina_calls, mode = [0], {"t2": False}
            old_univ, old_sina, old_fetch = M.all_universe_symbols, M.sina_daily_from_minutes, M.fetch_remote_pair

            def sina(sym, day):
                sina_calls[0] += 1
                if sina_calls[0] == 1:           # T1 写循环已结束、report 未写
                    in_sina.set()
                    release.wait(30)
                return None

            def fetch(sym, start, end, cfg=None, timeout=0, include_d093=True):
                if not mode["t2"]:                # T1 = assess('mkt')：整批 mkt 超时
                    return ({}, {"selected": None, "errors": {"mkt": "TimeoutError: timed out"}},
                            {"mkt": {}, "d093": {}})
                bars = {DP: _daily(DP, 12.0, "mkt"), D: _daily(D, 12.0, "mkt")}
                return (bars, {"selected": "mkt", "errors": {}}, {"mkt": dict(bars), "d093": {}})

            M.all_universe_symbols = lambda asof, cfg=None: [S1, S2]
            M.sina_daily_from_minutes, M.fetch_remote_pair = sina, fetch
            orig_write = M.write_sources_health
            if not patched_kw:
                def drop_kw(report, keep_disk_cache_guard=False, **kw):
                    kw.pop("selected_sources_syms", None)
                    return orig_write(report, keep_disk_cache_guard=keep_disk_cache_guard, **kw)
                M.write_sources_health = drop_kw
            errs = []

            def t1():
                try:
                    M.assess_ready_source("mkt", D, CFG)
                except Exception as e:  # noqa: BLE001
                    errs.append("T1 " + repr(e))

            def t2():
                try:
                    M.ensure_bars([S2], "2099-01-01", D, CFG)
                except Exception as e:  # noqa: BLE001
                    errs.append("T2 " + repr(e))

            try:
                th1 = threading.Thread(target=t1); th1.start()
                assert in_sina.wait(30), "T1 没卡进 sina：编排失效"
                mode["t2"] = True
                th2 = threading.Thread(target=t2); th2.start(); th2.join()
                mid = json.load(open(os.path.join(td, "state", "sources_health.json"), encoding="utf-8"))
                release.set(); th1.join()
            finally:
                M.write_sources_health = orig_write
            h = json.load(open(os.path.join(td, "state", "sources_health.json"), encoding="utf-8"))
            g = h.get("cache_guard") or {}
            cache_s2 = {k: v.get("src") for k, v in (M.load_local_bars(S2) or {}).items()}
            jpath = os.path.join(td, "state", "bar_source_events.jsonl")
            jk = [(r.get("day"), r.get("kind")) for r in
                  (json.loads(l) for l in open(jpath, encoding="utf-8")) if r.get("symbol") == S2] \
                if os.path.exists(jpath) else []
            return {"errs": errs, "mid_selected_S2": (mid.get("selected_sources") or {}).get(S2),
                    "final_keys": sorted((h.get("selected_sources") or {}).keys()),
                    "mid_guard": [e.get("kind") for e in (mid.get("cache_guard") or {}).get("last_events") or []],
                    "final_selected_S2": (h.get("selected_sources") or {}).get(S2),
                    "final_guard": [e.get("kind") for e in g.get("last_events") or []],
                    "final_counts": g.get("source_counts_on_health_date"),
                    "cache_s2": cache_s2, "journal_S2": jk}
        finally:
            C.BASE = old_base
            M.all_universe_symbols, M.sina_daily_from_minutes, M.fetch_remote_pair = old_univ, old_sina, old_fetch


def test_selected_sources_fence():
    r = _run_selected_sources_fence(True)
    assert not r["errs"], r
    # 中间态：T2 已把 S2 写进磁盘 latest
    assert r["mid_selected_S2"] == {"2099-01-19": "mkt", D: "mkt"}, r
    assert r["mid_guard"] == ["source_change", "fill"], r
    # 终态：selected_sources 必须与 cache/bars 一致，不能退回 T1 的旧快照
    assert r["cache_s2"] == {"2099-01-19": "mkt", D: "mkt"}, r
    assert r["final_selected_S2"] == r["cache_s2"], ("selected_sources 被旧快照盖回", r)
    assert r["final_guard"] == ["source_change", "fill"], ("cache_guard 也丢了", r)
    assert r["final_counts"] == {"d093": 1, "mkt": 1}, r
    # a1de #6601 新发现 1：assess 的重读集合是 universe ∪ {指数}（syms），指数漏了就少 1 键来源图。
    assert "sh000300" in r["final_keys"], ("指数不在重读集合里（selected_sources_syms 漏指数）", r)
    assert ("2099-01-19", "source_change") in r["journal_S2"] and (D, "fill") in r["journal_S2"], r
    print("W9 ok: selected_sources follows disk (incl. index)")


def test_selected_sources_fence_has_teeth():
    """变异对照：把调用点的 selected_sources_syms 丢掉（退回 81e082b 行为）→ 来源图必须退回旧快照。"""
    r = _run_selected_sources_fence(False)
    assert not r["errs"], r
    assert r["mid_selected_S2"] == {"2099-01-19": "mkt", D: "mkt"}, ("编排失效", r)
    assert r["final_guard"] == ["source_change", "fill"], ("cache_guard 栅栏不应受影响", r)
    assert r["final_selected_S2"] == {"2099-01-19": "d093"}, ("去掉 selected_sources 栅栏仍正确 → 测试无分辨力", r)
    print("W9 teeth ok: no-fence selected_sources reverted to stale snapshot")


def _run_refresh_audit_fence(refresh_fence_off=False):
    """W8b 编排（a1de probe_refresh_audit_fence 收编）：refresh 取数后的 health 读上卡 T1。"""
    with tempfile.TemporaryDirectory(prefix="sl-refresh-fence-") as td:
        old_base = C.BASE
        C.BASE = td
        orig_write = M.write_sources_health
        try:
            os.makedirs(os.path.join(td, "cache", "bars"), exist_ok=True)
            os.makedirs(os.path.join(td, "state"), exist_ok=True)
            for k in ("_BARS_MEM", "_BARS_STAT", "_LAST_FETCH", "_FETCHED_TAIL"):
                getattr(M, k).clear()
            S1 = "sh600001"
            hp = os.path.join(td, "state", "sources_health.json")
            C.atomic_write_json(hp, {"version": 1, "date": D, "ready": True, "ready_asof": D, "ready_source": "mkt",
                                     "ready_reasons": [], "sources": {}, "reconciliation": {}, "mkt_probe": {},
                                     "selected_sources": {S1: {D: "d093"}}, "audit_pending": ["d093"],
                                     "cache_guard": {"same_value_source_changes_total": 0, "seed_marker": "SEED"}})
            old_univ, old_sina, old_fetch, old_read = (M.all_universe_symbols, M.sina_daily_from_minutes,
                                                       M.fetch_remote_pair, C.read_json)
            M.all_universe_symbols = lambda asof, cfg=None: [S1]
            M.sina_daily_from_minutes = lambda sym, day: None
            M.fetch_remote_pair = lambda *a, **k: ({}, {"selected": None, "errors": {"mkt": "TimeoutError: timed out"}},
                                                    {"mkt": {}, "d093": {}})
            if refresh_fence_off:
                def no_fence(report, keep_disk_cache_guard=False, **kw):
                    return orig_write(report, keep_disk_cache_guard=False, **kw)
                M.write_sources_health = no_fence
            in_read, release, arm, blocks = threading.Event(), threading.Event(), [False], [0]

            def read_json(path, default=None):
                doc = old_read(path, default)
                if arm[0] and os.path.abspath(str(path)) == os.path.abspath(hp):
                    arm[0] = False
                    blocks[0] += 1
                    in_read.set()
                    release.wait(30)
                return doc

            C.read_json = read_json
            errs, ret = [], {}

            def t1():
                try:
                    arm[0] = True
                    ret["r"] = M.refresh_source_audit(D, CFG)
                except Exception as e:  # noqa: BLE001
                    errs.append("T1 " + repr(e))

            def t2():
                try:
                    M._record_cache_events([{"symbol": S1, "day": D, "at": C.now_bj().isoformat(),
                                             "kind": "same_value_source_change", "from_src": "d093", "to_src": "mkt",
                                             "same_value": True, "previous_close": 10.0, "close": 10.0,
                                             "previous_volume": 1000.0, "volume": 1000.0}])
                except Exception as e:  # noqa: BLE001
                    errs.append("T2 " + repr(e))

            try:
                th1 = threading.Thread(target=t1); th1.start()
                assert in_read.wait(30), "T1 没卡进 health 读：编排失效"
                th2 = threading.Thread(target=t2); th2.start(); th2.join()
                mid = json.load(open(hp, encoding="utf-8"))
                release.set(); th1.join()
            finally:
                C.read_json = old_read
                M.write_sources_health = orig_write
            h = json.load(open(hp, encoding="utf-8"))
            g = h.get("cache_guard") or {}
            ap = os.path.join(td, "state", "sources_health", D + ".json")
            arch = json.load(open(ap, encoding="utf-8")) if os.path.exists(ap) else {}
            return {"errs": errs, "t1_blocks": blocks[0],
                    "mid_total": (mid.get("cache_guard") or {}).get("same_value_source_changes_total"),
                    "final_total": g.get("same_value_source_changes_total"),
                    "archive_total": (arch.get("cache_guard") or {}).get("same_value_source_changes_total"),
                    "returned_total": ((ret.get("r") or {}).get("cache_guard") or {}).get("same_value_source_changes_total"),
                    "ready": h.get("ready"), "audit_pending": h.get("audit_pending")}
        finally:
            C.BASE = old_base
            M.all_universe_symbols, M.sina_daily_from_minutes, M.fetch_remote_pair = old_univ, old_sina, old_fetch
            M.write_sources_health = orig_write


def test_refresh_audit_fence():
    r = _run_refresh_audit_fence(False)
    assert not r["errs"] and r["t1_blocks"] == 1 and r["mid_total"] == 1, r
    assert r["final_total"] == 1, ("refresh 整份覆盖写把 cache_guard 抹回旧值", r)
    assert r["archive_total"] == 1, ("每日档案也要是 1", r)
    assert r["ready"] is True and r["audit_pending"] == [], r
    print("W8b ok: refresh call-site fence holds")


def test_refresh_audit_fence_has_teeth():
    """变异对照：refresh 调用点退回默认（a1de 变异 A）→ 必须回到 0。"""
    r = _run_refresh_audit_fence(True)
    assert not r["errs"] and r["t1_blocks"] == 1 and r["mid_total"] == 1, r
    assert r["final_total"] == 0, ("refresh 调用点退回默认仍为 1 → 测试无分辨力", r)
    print("W8b teeth ok: refresh no-fence → 0")


def _run_selected_sources_lock_held():
    """W9b：重读必须在全局锁内。T1 卡在 write_sources_health 的重读里（值已读、未返回），
    此时 T2 = ensure_bars([S2]) 跑 → 修后 T2 会被 T1 持有的全局锁挡住（flog 落盘要全局锁）→ 仍 alive；
    若重读在锁外（变异 M3）→ T2 跑完 → not alive。"""
    with tempfile.TemporaryDirectory(prefix="sl-sel-src-lock-") as td:
        old_base = C.BASE
        C.BASE = td
        try:
            os.makedirs(os.path.join(td, "cache", "bars"), exist_ok=True)
            os.makedirs(os.path.join(td, "state"), exist_ok=True)
            for k in ("_BARS_MEM", "_BARS_STAT", "_LAST_FETCH", "_FETCHED_TAIL"):
                getattr(M, k).clear()
            S1, S2, DP = "sh600001", "sh600002", "2099-01-19"
            M.save_local_bars(S1, {D: _daily(D, 10.0, "d093")})
            M.save_local_bars(S2, {DP: _daily(DP, 10.0, "d093")})
            M.save_local_bars("sh000300", {})
            C.atomic_write_json(os.path.join(td, "state", "sources_health.json"),
                                {"version": 1, "date": D, "ready": True, "ready_asof": D, "ready_source": "mkt",
                                 "sources": {}, "reconciliation": {},
                                 "selected_sources": {S1: {D: "d093"}, S2: {DP: "d093"}},
                                 "cache_guard": {"same_value_source_changes_total": 0}})
            arm, in_reread, release = [False], threading.Event(), threading.Event()
            t1_holder = {}
            old_univ, old_sina, old_fetch, old_load = (M.all_universe_symbols, M.sina_daily_from_minutes,
                                                       M.fetch_remote_pair, M.load_local_bars)

            def load(sym, use_mem=True):
                # 只卡 T1 线程、且已在 sina 钩子之后 arm 的那次 load（= write_sources_health 内的重读）
                if arm[0] and threading.current_thread() is t1_holder.get("t") and not in_reread.is_set():
                    arm[0] = False
                    in_reread.set()
                    release.wait(30)
                return old_load(sym, use_mem)

            def sina(sym, day):
                arm[0] = True                   # 写循环已结束、report 未写；下一次 T1 load 就是重读
                return None

            def fetch(sym, start, end, cfg=None, timeout=0, include_d093=True):
                if not mode["t2"]:
                    return ({}, {"selected": None, "errors": {"mkt": "TimeoutError: timed out"}},
                            {"mkt": {}, "d093": {}})
                bars = {DP: _daily(DP, 12.0, "mkt"), D: _daily(D, 12.0, "mkt")}
                return (bars, {"selected": "mkt", "errors": {}}, {"mkt": dict(bars), "d093": {}})

            mode = {"t2": False}
            M.all_universe_symbols = lambda asof, cfg=None: [S1, S2]
            M.sina_daily_from_minutes, M.fetch_remote_pair, M.load_local_bars = sina, fetch, load
            errs = []

            def t1():
                try:
                    M.assess_ready_source("mkt", D, CFG)
                except Exception as e:  # noqa: BLE001
                    errs.append("T1 " + repr(e))

            def t2():
                try:
                    M.ensure_bars([S2], "2099-01-01", D, CFG)
                except Exception as e:  # noqa: BLE001
                    errs.append("T2 " + repr(e))

            try:
                th1 = threading.Thread(target=t1); t1_holder["t"] = th1; th1.start()
                assert in_reread.wait(30), "T1 没卡进重读：编排失效"
                mode["t2"] = True
                th2 = threading.Thread(target=t2); th2.start()
                th2.join(3)
                t2_blocked_by_lock = th2.is_alive()
                disk_s2_during = {k: v.get("src") for k, v in
                                  (json.load(open(os.path.join(td, "cache", "bars", S2 + ".json"), encoding="utf-8")).get("bars") or {}).items()}
                release.set(); th1.join(30); th2.join(30)
            finally:
                M.load_local_bars = old_load
            h = json.load(open(os.path.join(td, "state", "sources_health.json"), encoding="utf-8"))
            return {"errs": errs, "t2_blocked_by_lock": t2_blocked_by_lock,
                    "disk_s2_during": disk_s2_during,
                    "final_selected_S2": (h.get("selected_sources") or {}).get(S2),
                    "final_guard": [e.get("kind") for e in (h.get("cache_guard") or {}).get("last_events") or []]}
        finally:
            C.BASE = old_base
            M.all_universe_symbols, M.sina_daily_from_minutes, M.fetch_remote_pair = old_univ, old_sina, old_fetch


def test_selected_sources_reread_under_lock():
    r = _run_selected_sources_lock_held()
    assert not r["errs"], r
    # T2 的 cache/bars 写入不依赖全局锁，应已完成
    assert r["disk_s2_during"] == {"2099-01-19": "mkt", D: "mkt"}, ("T2 没写盘：编排失效", r)
    # 但 T2 的 flog/health 同步要全局锁 → 必须还被 T1 挡着（证明重读在锁内）
    assert r["t2_blocked_by_lock"], ("T1 重读期间 T2 畅通跑完 → 重读不在全局锁内", r)
    assert r["final_selected_S2"] == {"2099-01-19": "mkt", D: "mkt"}, r
    assert r["final_guard"] == ["source_change", "fill"], r
    print("W9b ok: reread holds the global lock")


def test_selected_sources_reread_under_lock_has_teeth():
    """变异对照（猴子补丁 write_sources_health：把重读搬到锁外）→ T2 必须畅通跑完。"""
    orig = M.write_sources_health

    def reread_outside_lock(report, keep_disk_cache_guard=False, selected_sources_syms=None):
        if selected_sources_syms is not None:
            report = dict(report, selected_sources=M._selected_sources(
                {s: M.load_local_bars(s) for s in sorted(set(selected_sources_syms))}))
            selected_sources_syms = None
        return orig(report, keep_disk_cache_guard=keep_disk_cache_guard, selected_sources_syms=selected_sources_syms)

    M.write_sources_health = reread_outside_lock
    try:
        r = _run_selected_sources_lock_held()
    finally:
        M.write_sources_health = orig
    assert not r["errs"], r
    assert r["disk_s2_during"] == {"2099-01-19": "mkt", D: "mkt"}, ("编排失效", r)
    assert not r["t2_blocked_by_lock"], ("重读搬到锁外 T2 仍被挡 → 测试无分辨力", r)
    print("W9b teeth ok: reread outside lock lets T2 through")


def _run_refresh_selected_sources_fence(patched_kw=True, poolout=False):
    """W10（a1de #6601 新发现 2 收编）：refresh_source_audit 的 selected_sources 也要锁内重读。

    编排：T1 = refresh_source_audit，卡在取数之后那次 health 读（`old = C.read_json(...)` 读完、值未返回）；
    T2 = 先 save cache/bars（S1 D: d093→mkt）再 _record_cache_events([source_change d093→mkt]) 跑完；
    放行 T1 → final selected_sources[S1] 必须是磁盘真值 {DP: d093, D: mkt}，不是 T1 的 old 快照
    {DP: d093, D: d093}。patched_kw=False：调用点丢 selected_sources_syms（退回 117e887 行为）→ 必须退回。
    """
    with tempfile.TemporaryDirectory(prefix="sl-refresh-ss-") as td:
        old_base = C.BASE
        C.BASE = td
        orig_write = M.write_sources_health
        try:
            os.makedirs(os.path.join(td, "cache", "bars"), exist_ok=True)
            os.makedirs(os.path.join(td, "state"), exist_ok=True)
            for k in ("_BARS_MEM", "_BARS_STAT", "_LAST_FETCH", "_FETCHED_TAIL"):
                getattr(M, k).clear()
            S1, DP = "sh600001", "2099-01-19"
            M.save_local_bars(S1, {DP: _daily(DP, 10.0, "d093"), D: _daily(D, 10.0, "d093")})
            M.save_local_bars("sh000300", {D: _daily(D, 3000.0, "mkt")})
            S3 = "sh600999"                       # 池外旧键：cache/bars 有、universe 无
            if poolout:
                M.save_local_bars(S3, {D: _daily(D, 9.0, "d093")})
            hp = os.path.join(td, "state", "sources_health.json")
            C.atomic_write_json(hp, {"version": 1, "date": D, "ready": True, "ready_asof": D,
                                     "ready_source": "mkt", "ready_reasons": [], "sources": {},
                                     "reconciliation": {}, "mkt_probe": {},
                                     "selected_sources": {S1: {DP: "d093", D: "d093"}, "sh000300": {D: "mkt"},
                                                         **({S3: {D: "d093"}} if poolout else {})},
                                     "audit_pending": ["d093"],
                                     "cache_guard": {"same_value_source_changes_total": 0,
                                                     **({"source_counts_on_health_date": {"mkt": 1, "d093": 2}}
                                                        if poolout else {})}})
            old_univ, old_sina, old_fetch, old_read = (M.all_universe_symbols, M.sina_daily_from_minutes,
                                                       M.fetch_remote_pair, C.read_json)
            M.all_universe_symbols = lambda asof, cfg=None: sorted([S1, "sh000300"])
            M.sina_daily_from_minutes = lambda sym, day: None
            M.fetch_remote_pair = lambda *a, **k: (
                {}, {"selected": None, "errors": {"mkt": "TimeoutError: timed out"}}, {"mkt": {}, "d093": {}})
            if not patched_kw:
                def drop_kw(report, keep_disk_cache_guard=False, **kw):
                    kw.pop("selected_sources_syms", None)
                    return orig_write(report, keep_disk_cache_guard=keep_disk_cache_guard, **kw)
                M.write_sources_health = drop_kw
            arm, in_read, release, blocks = [False], threading.Event(), threading.Event(), [0]

            def read_json(path, default=None):
                doc = old_read(path, default)
                if arm[0] and os.path.abspath(str(path)) == os.path.abspath(hp):
                    arm[0] = False
                    blocks[0] += 1
                    in_read.set()
                    release.wait(30)
                return doc

            C.read_json = read_json
            errs = []

            def t1():
                try:
                    arm[0] = True
                    M.refresh_source_audit(D, CFG)
                except Exception as e:  # noqa: BLE001
                    errs.append("T1 " + repr(e))

            def t2():
                try:
                    M.save_local_bars(S1, {DP: _daily(DP, 10.0, "d093"), D: _daily(D, 12.0, "mkt")})
                    M._record_cache_events([{"symbol": S1, "day": D, "at": C.now_bj().isoformat(),
                                             "kind": "source_change", "from_src": "d093", "to_src": "mkt",
                                             "same_value": False, "previous_close": 10.0, "close": 12.0,
                                             "previous_volume": 1000.0, "volume": 1000.0}])
                except Exception as e:  # noqa: BLE001
                    errs.append("T2 " + repr(e))

            try:
                th1 = threading.Thread(target=t1); th1.start()
                assert in_read.wait(30), "T1 没卡进 health 读：编排失效"
                th2 = threading.Thread(target=t2); th2.start(); th2.join(30)
                mid = json.load(open(hp, encoding="utf-8"))
                release.set(); th1.join(30)
            finally:
                C.read_json = old_read
                M.write_sources_health = orig_write
            h = json.load(open(hp, encoding="utf-8"))
            g = h.get("cache_guard") or {}
            return {"errs": errs, "t1_blocks": blocks[0],
                    "mid_selected_S1": (mid.get("selected_sources") or {}).get(S1),
                    "final_selected_S1": (h.get("selected_sources") or {}).get(S1),
                    "final_keys": sorted((h.get("selected_sources") or {}).keys()),
                    "final_counts": g.get("source_counts_on_health_date"),
                    "final_guard": [e.get("kind") for e in g.get("last_events") or []],
                    "final_total": g.get("same_value_source_changes_total"),
                    "ready": h.get("ready"), "audit_pending": h.get("audit_pending")}
        finally:
            C.BASE = old_base
            M.all_universe_symbols, M.sina_daily_from_minutes, M.fetch_remote_pair = old_univ, old_sina, old_fetch
            M.write_sources_health = orig_write


def test_refresh_selected_sources_fence():
    r = _run_refresh_selected_sources_fence(True)
    assert not r["errs"] and r["t1_blocks"] == 1, r
    # 中间态：T2 已把 S1 D 改成 mkt
    assert r["mid_selected_S1"] == {"2099-01-19": "d093", D: "mkt"}, r
    # 终态：refresh 写回后来源图必须仍是磁盘真值（不是 T1 的 old 快照 {DP: d093, D: d093}）
    assert r["final_selected_S1"] == {"2099-01-19": "d093", D: "mkt"}, (
        "refresh 用旧 old 快照把 selected_sources 盖回", r)
    assert r["final_guard"] == ["source_change"], ("cache_guard 栅栏不应受影响", r)
    assert "sh000300" in r["final_keys"], ("指数不在 refresh 重读集合里（selected_sources_syms 漏指数）", r)
    assert r["ready"] is True and r["audit_pending"] == [], r
    print("W10 ok: refresh selected_sources reread under lock (incl. index)")


def test_refresh_selected_sources_fence_has_teeth():
    """变异对照：refresh 调用点丢 selected_sources_syms（117e887 行为）→ 必须退回旧快照。"""
    r = _run_refresh_selected_sources_fence(False)
    assert not r["errs"] and r["t1_blocks"] == 1, r
    assert r["mid_selected_S1"] == {"2099-01-19": "d093", D: "mkt"}, ("编排失效", r)
    assert r["final_selected_S1"] == {"2099-01-19": "d093", D: "d093"}, (
        "refresh 调用点不去掉栅栏也正确 → 测试无分辨力", r)
    print("W10 teeth ok: refresh no-reread → stale snapshot reverted")


def _recount(sel, day):
    counts = {}
    for sources in (sel or {}).values():
        src = sources.get(day)
        if src:
            counts[src] = counts.get(src, 0) + 1
    return counts


def test_refresh_counts_follow_reread():
    """W11：refresh 重读后 source_counts_on_health_date 必须与同一份 health 的 selected_sources 自洽。"""
    r = _run_refresh_selected_sources_fence(True, poolout=True)
    assert not r["errs"] and r["t1_blocks"] == 1, r
    assert r["final_selected_S1"] == {"2099-01-19": "d093", D: "mkt"}, r
    assert r["final_keys"] == ["sh000300", "sh600001"], ("池外键应随重读消失", r)
    assert r["final_counts"] == {"mkt": 2}, ("counts 应按重读后的来源图重算（S1+指数，池外不计）", r)
    assert r["final_counts"] == _recount({"sh600001": r["final_selected_S1"], "sh000300": {D: "mkt"}}, D), r
    assert r["final_guard"] == ["source_change"], ("last_events 等 guard 字段不得被重算抹掉", r)
    print("W11 ok: refresh recounts source_counts_on_health_date after reread")


def test_refresh_counts_follow_reread_has_teeth():
    """变异对照：write_sources_health 不重算 → final_counts 留旧值（含池外残留）且与 final 来源图不一致。"""
    with tempfile.TemporaryDirectory(prefix="sl-counts-teeth-") as td:
        old_base = C.BASE
        C.BASE = td
        orig_write = M.write_sources_health
        orig_counts = M._recount_source_counts
        try:
            os.makedirs(os.path.join(td, "cache", "bars"), exist_ok=True)
            os.makedirs(os.path.join(td, "state"), exist_ok=True)
            for k in ("_BARS_MEM", "_BARS_STAT", "_LAST_FETCH", "_FETCHED_TAIL"):
                getattr(M, k).clear()
            S1, DP = "sh600001", "2099-01-19"
            M.save_local_bars(S1, {DP: _daily(DP, 10.0, "d093"), D: _daily(D, 12.0, "mkt")})
            M.save_local_bars("sh000300", {D: _daily(D, 3000.0, "mkt")})
            hp = os.path.join(td, "state", "sources_health.json")
            C.atomic_write_json(hp, {"version": 1, "date": D, "ready": True, "ready_asof": D,
                                     "ready_source": "mkt", "ready_reasons": [], "sources": {},
                                     "reconciliation": {}, "mkt_probe": {},
                                     "selected_sources": {S1: {DP: "d093", D: "d093"}, "sh000300": {D: "mkt"},
                                                         "sh600999": {D: "d093"}},
                                     "audit_pending": [],
                                     "cache_guard": {"same_value_source_changes_total": 7,
                                                     "source_counts_on_health_date": {"mkt": 1, "d093": 2}}})
            # 变异对照：关掉重算（修前的行为 = 留旧 counts）
            M._recount_source_counts = lambda selected, day: {"mkt": 1, "d093": 2}
            M.write_sources_health({"version": 1, "date": D, "ready": True, "ready_asof": D, "ready_source": "mkt",
                                    "ready_reasons": [], "sources": {}, "reconciliation": {}, "mkt_probe": {},
                                    "selected_sources": {S1: {DP: "d093", D: "d093"}, "sh000300": {D: "mkt"},
                                                        "sh600999": {D: "d093"}},
                                    "audit_pending": [], "cache_rule": "date_union;today_mkt;history_d093;missing_sina"},
                                   keep_disk_cache_guard=True, selected_sources_syms=[S1, "sh000300"])
            h = json.load(open(hp, encoding="utf-8"))
            g = h.get("cache_guard") or {}
            sel = h.get("selected_sources") or {}
            assert sorted(sel) == ["sh000300", S1] and sel[S1][D] == "mkt", ("重读本身应生效", sel)
            assert g.get("source_counts_on_health_date") == {"mkt": 1, "d093": 2}, (
                "teeth 编排失效：旧 counts 没留住", g)
            assert g["source_counts_on_health_date"] != _recount(sel, D), "teeth 编排失效：旧值恰好等于重算值"
            assert g.get("same_value_source_changes_total") == 7, "其它 guard 字段应保留"
            print("W11 teeth ok: no-recount → stale counts (incl. dropped pool-out key) survive")
        finally:
            C.BASE = old_base
            M.write_sources_health = orig_write
            M._recount_source_counts = orig_counts




def test_recount_uses_report_date_not_latest_date():
    """W11b：counts 必须按 report.date（新就绪日）重算，不是按磁盘 latest.date（上一交易日）。

    生产形状（01-04 首触 assess('mkt')）：latest.date=12-31 ≠ report.date=01-04；
    若 _hd 取 latest.date，counts 会按旧日重算 → 与 final selected_sources 在新日的数据对不上。
    直调 write_sources_health（不走 W10/W11 编排）：health 预置 date=D0、来源图 {S1:{D0:d093}}，
    report.date=D、来源图经 selected_sources_syms 重读为 S1={D0:d093, D:mkt} + 指数={D:mkt}
    → final counts 必须 == 在 D 日重算 {mkt: 2}（不是 D0 日的 {d093: 1}）。
    """
    with tempfile.TemporaryDirectory(prefix="sl-counts-date-") as td:
        old_base = C.BASE
        C.BASE = td
        try:
            os.makedirs(os.path.join(td, "cache", "bars"), exist_ok=True)
            os.makedirs(os.path.join(td, "state"), exist_ok=True)
            for k in ("_BARS_MEM", "_BARS_STAT", "_LAST_FETCH", "_FETCHED_TAIL"):
                getattr(M, k).clear()
            S1, D0 = "sh600001", "2099-01-19"
            M.save_local_bars(S1, {D0: _daily(D0, 10.0, "d093"), D: _daily(D, 12.0, "mkt")})
            M.save_local_bars("sh000300", {D: _daily(D, 3000.0, "mkt")})
            hp = os.path.join(td, "state", "sources_health.json")
            C.atomic_write_json(hp, {"version": 1, "date": D0, "ready": True, "ready_asof": D0,
                                     "ready_source": "mkt", "ready_reasons": [], "sources": {},
                                     "reconciliation": {}, "mkt_probe": {},
                                     "selected_sources": {S1: {D0: "d093"}}, "audit_pending": [],
                                     "cache_guard": {"same_value_source_changes_total": 3,
                                                     "source_counts_on_health_date": {"d093": 1}}})
            report = {"version": 1, "date": D, "ready": True, "ready_asof": D, "ready_source": "mkt",
                      "ready_reasons": [], "sources": {}, "reconciliation": {}, "mkt_probe": {},
                      "selected_sources": {S1: {D0: "d093", D: "d093"}}, "audit_pending": [],
                      "cache_rule": "date_union;today_mkt;history_d093;missing_sina"}
            M.write_sources_health(report, keep_disk_cache_guard=True,
                                   selected_sources_syms=[S1, "sh000300"])
            h = json.load(open(hp, encoding="utf-8"))
            g = h.get("cache_guard") or {}
            sel = h.get("selected_sources") or {}
            assert h.get("date") == D, h.get("date")
            assert g.get("source_counts_on_health_date") == _recount(sel, D), (
                "counts 不是按 report.date 重算的（是否取了磁盘 latest.date？）", g, _recount(sel, D))
            assert g.get("source_counts_on_health_date") == {"mkt": 2}, g
            assert g.get("source_counts_on_health_date") != _recount(sel, D0), g
            assert g.get("same_value_source_changes_total") == 3, "其它 guard 字段应保留"
            print("W11b ok: counts recounted at report.date (not latest.date)")
        finally:
            C.BASE = old_base


def test_recount_uses_report_date_when_not_ready():
    """W11c（a1de #6789 观察 2）：report.ready=False 时 counts 也必须按 report.date 重算。

    形状（01-04 首触 assess('mkt') 未就绪：mkt 不满 201 或缺指数）：latest.date=D0=12-31、
    report.date=D=01-04、report.ready=False、report.ready_asof=None。HEAD 的 _hd 取 report.date；
    若有人把 _hd 改成 date if report.ready else ""（已就绪日才重算），counts 会留在 D0 的旧值
    {d093:1}，与同一份 health 在 D 日的来源图对不上（13 例全部 ready=True，钉不住这条）。
    """
    with tempfile.TemporaryDirectory(prefix="sl-counts-notready-") as td:
        old_base = C.BASE
        C.BASE = td
        try:
            os.makedirs(os.path.join(td, "cache", "bars"), exist_ok=True)
            os.makedirs(os.path.join(td, "state"), exist_ok=True)
            for k in ("_BARS_MEM", "_BARS_STAT", "_LAST_FETCH", "_FETCHED_TAIL"):
                getattr(M, k).clear()
            S1, D0 = "sh600001", "2099-01-19"
            M.save_local_bars(S1, {D0: _daily(D0, 10.0, "d093"), D: _daily(D, 12.0, "mkt")})
            M.save_local_bars("sh000300", {D: _daily(D, 3000.0, "mkt")})
            hp = os.path.join(td, "state", "sources_health.json")
            C.atomic_write_json(hp, {"version": 1, "date": D0, "ready": True, "ready_asof": D0,
                                     "ready_source": "mkt", "ready_reasons": [], "sources": {},
                                     "reconciliation": {}, "mkt_probe": {},
                                     "selected_sources": {S1: {D0: "d093"}}, "audit_pending": [],
                                     "cache_guard": {"same_value_source_changes_total": 3,
                                                     "source_counts_on_health_date": {"d093": 1}}})
            report = {"version": 1, "date": D, "ready": False, "ready_asof": None, "ready_source": None,
                      "ready_reasons": ["mkt_coverage<0.98"], "sources": {}, "reconciliation": {},
                      "mkt_probe": {}, "selected_sources": {S1: {D0: "d093", D: "d093"}},
                      "audit_pending": [],
                      "cache_rule": "date_union;today_mkt;history_d093;missing_sina"}
            M.write_sources_health(report, keep_disk_cache_guard=True,
                                   selected_sources_syms=[S1, "sh000300"])
            h = json.load(open(hp, encoding="utf-8"))
            g = h.get("cache_guard") or {}
            sel = h.get("selected_sources") or {}
            assert h.get("date") == D and h.get("ready") is False and h.get("ready_asof") is None, h
            assert sorted(sel) == ["sh000300", S1] and sel[S1][D] == "mkt", sel
            assert g.get("source_counts_on_health_date") == _recount(sel, D), (
                "ready=False 时 counts 没按 report.date 重算（是否把 ready 当条件？）", g, _recount(sel, D))
            assert g.get("source_counts_on_health_date") == {"mkt": 2}, g
            assert g.get("source_counts_on_health_date") != _recount(sel, D0), g
            assert g.get("same_value_source_changes_total") == 3, "其它 guard 字段应保留"
            print("W11c ok: ready=False still recounts counts at report.date")
        finally:
            C.BASE = old_base

if __name__ == "__main__":
    test_fence()
    test_fence_has_teeth()
    test_selected_sources_fence()
    test_selected_sources_fence_has_teeth()
    test_selected_sources_reread_under_lock()
    test_selected_sources_reread_under_lock_has_teeth()
    test_refresh_audit_fence()
    test_refresh_audit_fence_has_teeth()
    test_refresh_selected_sources_fence()
    test_refresh_selected_sources_fence_has_teeth()
    test_refresh_counts_follow_reread()
    test_refresh_counts_follow_reread_has_teeth()
    test_recount_uses_report_date_not_latest_date()
    test_recount_uses_report_date_when_not_ready()
    print("ALL OK")
