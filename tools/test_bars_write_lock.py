#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cache/bars 整文件「读—改—写」的跨进程锁 + 同源改值不再静默（听澜 e62e mail#5158）。

背景：`_LOCK` 只在单进程内生效、且只包住单次 load / save。引擎与研究工具并发跑时，两个进程各自
load→merge→save 同一个 cache/bars/<sym>.json 会**丢更新**——生产实测 sh600309 2018-08-06：
journal 07:54:07 记 d093→mkt 47.05，cache 现值却是 d093/47.04，之后 journal 再无该 (sym,day) 行、flog.cache_changes 也无。
归因（2027-01-02 复核 e62e mail#5726 §三后修正；a1de mail#5901 再修正触发源）：**丢更新发生在 07:54 同批并发**——
07:54 那批的 raw.d093 为空（超时/断连/静默空）→ _merge_source_maps 把窗口内全部 d093≠mkt 的日子换到 mkt（sh600031
同秒 5 天、sh600276/sh600309 各 1 天；窄窗口 end=历史日一次最多换 1 天，解释不了）；同时另一线程用**取数前旧快照**
（d093/47.04）合并 → refresh（不进 journal、不进 cache_changes）→ save 整文件盖回。12:58 那批只是把已是 d093/47.04
的文件又 refresh 了一遍（若 07:54 真落了盘，12:58 必留 source_change 行）。V 钉住「并发盖回必须可见」，W 钉住触发源本身。
另外同源但值变了原先记 kind="refresh"，而 _record_cache_events 会把 refresh 丢掉 → 静默改值。

覆盖：
  A 同源改值 → kind=value_change，带 previous_close/close，进 journal；来源图（selected_sources）不变；
  B 同源同值 → 仍是 refresh，不进 journal、不刷 cache_guard；
  C 对照组（无锁、确定性时序）证明丢更新确实会发生：先读快照 → 别人整份写回 → 自己用旧快照写回；
  D 带锁的两进程 × 40 轮并发读改写同一文件 → 一条更新都不丢；
  E 带锁的两线程同进程并发 → 一条不丢（flock 按 open file description 互斥，同进程不同线程也互斥）；
  F _update_one_symbol 在锁内**重新读盘**：取数期间别的进程写进的新行不会被本次合并盖掉；
  G 锁降级：state 目录建不出锁文件 → yield False、不抛、取数照常（绝不阻断）；
  H 同线程嵌套取锁可重入（ensure_bars 落 flog 时已持锁 → _record_cache_events 再取一次）；
  I 两档锁：标的锁只挡同一文件，不同标的互不阻塞（200 只仍是并行落盘，不是全局串行）；
  J journal 行序 = 实际合并顺序：合并与该标的的 journal 追加在同一个临界区里，两进程并发改同一
    (sym, day) 后，journal 最后一条的 close 必等于磁盘现值；
  K assess_ready_source 的整文件覆盖写现在**记账**（fill / source_change / value_change），且写什么值
    一个字没变；_update_one_symbol 已记账的行不会被 _record_cache_events 重复追加。
  M/N/O history_floor（49fc4cd）：M 缓存从首交易日起只抓尾部；N 缺早期段仍整表；O 无指数日历回退 need_start。
  P allow_net=False 且什么都没变 → 不抓网、不写 flog、不留锁文件（7658f9b）。
  Q **同值容差绝对底 1e-3**（a1de mail#5577 D5）：指数 3,985 点两源舍入差（mkt 4 位 + d093 3 位，上界 1e-3）
    原判「非同值」进 journal，现判同值（不写 journal、只计数）；0.01 的真实分歧仍是非同值。
  U **容差是绝对值不是相对值**（e62e mail#5664 误读「相对差 2.13e-4 会被吞」）：47.05/47.04 绝对差 0.01
    → 仍进 journal；相对公式 max(1e-3*|a|,0.005) 会吞 47.05/47.04、1568.0/1568.01、1568.0/1569.5。
  R **_HISTORY_FLOOR_CACHE 键含 C.BASE**（D6）：同进程换 BASE 后不得命中旧键。
  S **floor 与 need_start 的三种关系**（F2）：need_start 晚于指数末日 → 回退 need_start；早于指数首日 →
    指数首日（日历本身没有 2015–2016，不是缺口；抬到指数首日才不会每票整表回 2015）；生产口径 2017-01-03 不变。
  T **日历读失败不缓存**（F3）：异常路径直接返回 need_start 且不写缓存，之后日历恢复要能算出真 floor。
  V **生产序列复现**（e62e mail#5726 §三）：并发线程先写 mkt/47.05 → 本线程后到 47.04（历史日 d093 优先）。
    锁前：后到者用取数前旧快照（d093/47.04）合并 → refresh 静默盖回；锁后：锁内重读拿到 mkt/47.05 →
    必须记 source_change mkt→d093（journal + cache_changes 可见），且磁盘末值 == journal 末行 close。
  W **触发源=d093 当批空**（a1de mail#5901）：raw.d093 空（errors.d093=TimeoutError）→ 窗口内**多日同秒** d093→mkt
    （生产 07:54 形态；end 逻辑做不到）→ 每行带 batch_errors → d093 恢复后换回 → journal 两段都可见、磁盘==journal 末行；
    正常批（errors 空）的行**不带** batch_errors（零字节）。
  W2 **batch_errors 的 kind 覆盖面**（a1de mail#5957 C 收编其 V3；W 只钉 source_change，M4「只挂 source_change」会存活）：
    Y1 尾部日（end）本地 src=d093、d093 当批空 → mkt 同值受控升级（tail_day_source_preferred_upgrade）→ source_upgrade 带 batch_errors；
       （生产 01-01 23:36 sh600011 / 23:36 sh600276 / 23:44 sh601166 三批 = 「历史日 source_change + end 日 source_upgrade 同秒」混合签名）
    Y2 同源 mkt→mkt 上游回改值（d093 当批空）→ value_change 带 batch_errors；
    Z1/Z2 对照：正常批（errors 空）下同两条路径**不带** batch_errors。
  W3 **batch_errors 白名单的另一侧：fill 行永不带**（a1de mail#6074 C）：M4d「`if batch_errors:`」不筛 kind 在 W/W2/X/X2 下
    存活（fill 行会带上 d093 超时）。本用例在 _update_one_symbol 两条路径（本地空 → fill；本地有 → 缺口 fill）钉住
    fill 不带、同批 source_change 带；变异 M4d 必 rc=1。
  W4 **assess_ready_source 路径的 batch_errors**（a1de mail#6074 B 次生）：旧 _classify_overwrite 不读 summary.errors，
  W5 **assess 的 batch_errors 来自本批而非进程级 _LAST_FETCH**（a1de mail#6267 B）：同进程另一线程在本批写入途中覆盖
    _LAST_FETCH[sym] 会把正常批的行标上别批的错误（假阳性）/ 超时批的行丢掉自己的（假阴性）。两线程确定性编排
    （B 写 10 行 → 放行 A 取数并等它覆盖 → B 继续）：B 行不带、A 行带。641cf94 下必红。
  W6 **可达路径**（a1de mail#6267 C）：assess('mkt') include_d093=False 永远产不出 batch_errors（mkt 空 ⟹ fetched 空 ⟹ 0 事件，
    写成断言）；真实可达的是回退 assess('d093') + d093 超时 → source_change 带 batch_errors.d093（W4 钉的是不可达路径）。
    用真实 fetch_remote_pair、只 patch _http_json。
  W7 **assess 路径 source_upgrade 带、same_value 的 example 不带**（a1de mail#6267 C）：M4n「白名单去 source_upgrade」/
    M4i/M4u「白名单加 same_value」会存活。
    01-04 首触 assess('mkt') 若 mkt 当批超时，source_change 行事后不可见。现与 _update_one_symbol 同白名单：
    超时批 source_change / value_change / source_upgrade 带、fill 与 same_value 不带；正常批零字节。
隔离 tempdir，零生产读写、无网络。
"""
import collections
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

BASE = str(Path(__file__).resolve().parents[1])
sys.path.insert(0, BASE + "/src")
import common as C  # noqa: E402
import market as M  # noqa: E402

SYM = "sh600001"
D = "2099-01-07"
CFG = {"universe": {"index_symbol": "sh000300", "extra_universe_symbols": []},
       "data": {"history_start": "2099-01-01", "fetch_workers": 2,
                "fetch_timeout_s": 0.01, "parallel_history_refresh": True,
                "readiness": {"coverage_min": 0.98, "sina_reference_min": 0.0,
                              "price_rel_tolerance": 0.005, "price_abs_floor": 0.02,
                              "volume_rel_tolerance": 0.10, "divergence_ratio_max": 0.02,
                              "retry_seconds": 300}},
       "schedule": {"eod_ready_hms": "15:30:00"}}


def daily(day, close=10.0, volume=1000.0, src="d093"):
    return {"ts": day, "open": close, "high": close, "low": close, "close": close,
            "volume": volume, "prev_close": close, "amount": close * volume,
            "src": src, "sources": {"price": src, "volume": src}}


def _fresh(td):
    os.makedirs(os.path.join(td, "cache", "bars"), exist_ok=True)
    os.makedirs(os.path.join(td, "state"), exist_ok=True)
    M._BARS_MEM.clear(); M._BARS_STAT.clear(); M._LAST_FETCH.clear(); M._FETCHED_TAIL.clear()
    M._BARS_LOCK_STATS.update({"acquired": 0, "reentrant": 0, "degraded": 0})


def _journal(td):
    p = os.path.join(td, "state", "bar_source_events.jsonl")
    if not os.path.exists(p):
        return []
    return [json.loads(x) for x in open(p, encoding="utf-8") if x.strip()]


def test_a_value_change_is_journalled():
    with tempfile.TemporaryDirectory(prefix="bars-lock-a-") as td:
        _fresh(td)
        C.BASE = td
        local = {D: daily(D, 10.0)}
        ev = M._merge_cache_bar(local, D, daily(D, 10.5), tail_day=False)
        assert ev["kind"] == "value_change", ev
        assert ev["previous_close"] == 10.0 and ev["close"] == 10.5 and ev["same_value"] is False, ev
        assert local[D]["close"] == 10.5, local[D]
        C.atomic_write_json(os.path.join(td, "state", "sources_health.json"),
                            {"date": D, "ready": True, "ready_asof": D,
                             "selected_sources": {SYM: {D: "d093"}}})
        M._record_cache_events([dict(ev, symbol=SYM)])
        j = _journal(td)
        assert len(j) == 1 and j[0]["kind"] == "value_change", j
        h = json.load(open(os.path.join(td, "state", "sources_health.json"), encoding="utf-8"))
        assert h["selected_sources"][SYM][D] == "d093", h["selected_sources"]        # 来源图不变
        assert h["cache_guard"]["last_batch_events"] == 1
        assert "bars_write_lock" in h["cache_guard"], h["cache_guard"]
        return {"kind": ev["kind"], "journal": len(j)}


def test_b_same_value_is_refresh():
    with tempfile.TemporaryDirectory(prefix="bars-lock-b-") as td:
        _fresh(td)
        C.BASE = td
        local = {D: daily(D, 10.0)}
        ev = M._merge_cache_bar(local, D, daily(D, 10.0), tail_day=False)
        assert ev["kind"] == "refresh", ev
        M._record_cache_events([dict(ev, symbol=SYM)])
        assert _journal(td) == [], _journal(td)
        return {"kind": ev["kind"]}


def test_c_control_lost_update_without_lock():
    """对照组：不加锁、时序确定 → 必丢更新（证明 D/E 不是空测）。"""
    with tempfile.TemporaryDirectory(prefix="bars-lock-c-") as td:
        _fresh(td)
        C.BASE = td
        M.save_local_bars(SYM, {D: daily(D)})
        stale = dict(M.load_local_bars(SYM, use_mem=False))          # A 读快照
        other = dict(M.load_local_bars(SYM, use_mem=False))          # B 读—改—写（完整）
        other["2099-01-08"] = daily("2099-01-08")
        M.save_local_bars(SYM, other)
        stale["2099-01-09"] = daily("2099-01-09")                    # A 用旧快照写回
        M.save_local_bars(SYM, stale)
        disk = M.load_local_bars(SYM, use_mem=False)
        assert "2099-01-08" not in disk, disk                        # B 的更新被盖掉
        assert "2099-01-09" in disk
        return {"lost": "2099-01-08"}


_STRESS = r'''
import os, sys
sys.path.insert(0, %(src)r)
import common as C
import market as M
C.BASE = %(td)r
sym, tag, n = %(sym)r, %(tag)r, %(n)d
M._BARS_MEM.clear(); M._BARS_STAT.clear()
for i in range(n):
    with M._bars_file_lock():
        bars = dict(M.load_local_bars(sym, use_mem=False))
        bars["%%s-%%03d" %% (tag, i)] = {"ts": "x", "close": 1.0, "src": "d093"}
        M.save_local_bars(sym, bars)
'''


def test_d_two_processes_no_lost_update():
    with tempfile.TemporaryDirectory(prefix="bars-lock-d-") as td:
        _fresh(td)
        C.BASE = td
        M.save_local_bars(SYM, {D: daily(D)})
        procs = []
        for tag in ("p1", "p2"):
            code = _STRESS % {"src": BASE + "/src", "td": td, "sym": SYM, "tag": tag, "n": 40}
            procs.append(subprocess.Popen([sys.executable, "-c", code], cwd=td))
        rcs = [p.wait() for p in procs]
        assert rcs == [0, 0], rcs
        disk = M.load_local_bars(SYM, use_mem=False)
        want = {D} | {f"{t}-{i:03d}" for t in ("p1", "p2") for i in range(40)}
        assert want <= set(disk), sorted(want - set(disk))[:10]
        return {"keys": len(disk), "expected": len(want)}


def test_e_two_threads_no_lost_update():
    with tempfile.TemporaryDirectory(prefix="bars-lock-e-") as td:
        _fresh(td)
        C.BASE = td
        M.save_local_bars(SYM, {D: daily(D)})
        errs = []

        def work(tag):
            try:
                for i in range(40):
                    with M._bars_file_lock():
                        bars = dict(M.load_local_bars(SYM, use_mem=False))
                        bars[f"{tag}-{i:03d}"] = {"ts": "x", "close": 1.0, "src": "d093"}
                        M.save_local_bars(SYM, bars)
            except Exception as e:  # noqa: BLE001
                errs.append(repr(e))

        ts = [threading.Thread(target=work, args=(t,)) for t in ("t1", "t2")]
        [t.start() for t in ts]
        [t.join() for t in ts]
        assert not errs, errs
        disk = M.load_local_bars(SYM, use_mem=False)
        want = {D} | {f"{t}-{i:03d}" for t in ("t1", "t2") for i in range(40)}
        assert want <= set(disk), sorted(want - set(disk))[:10]
        return {"keys": len(disk), "lock_stats": dict(M._BARS_LOCK_STATS)}


def test_f_update_one_symbol_rereads_inside_lock():
    """取数期间别的进程往同一文件加了一行 → 本次合并不得把它盖掉（旧代码必丢）。"""
    with tempfile.TemporaryDirectory(prefix="bars-lock-f-") as td:
        _fresh(td)
        C.BASE = td
        M.save_local_bars(SYM, {"2099-01-05": daily("2099-01-05"), "2099-01-06": daily("2099-01-06")})
        path = os.path.join(td, "cache", "bars", f"{SYM}.json")

        def fetch(sym, start, end, cfg=None, timeout=20, include_d093=True):
            # 模拟「取数期间另一个进程整份写回并新增一行」
            d = json.load(open(path, encoding="utf-8"))
            d["bars"]["2099-01-04"] = daily("2099-01-04")
            C.atomic_write_json(path, d)
            return ({"2099-01-07": daily("2099-01-07", 11.0)},
                    {"selected": "d093", "errors": {}},
                    {"d093": {"2099-01-07": daily("2099-01-07", 11.0)}, "mkt": {}})

        old = M.fetch_remote_pair
        M.fetch_remote_pair = fetch
        try:
            flog = {}
            _, local = M._update_one_symbol(SYM, "2099-01-01", "2099-01-07", CFG, force=True,
                                            fetch_log=flog)
        finally:
            M.fetch_remote_pair = old
        disk = M.load_local_bars(SYM, use_mem=False)
        assert "2099-01-04" in disk, sorted(disk)                      # 别人的更新没被盖掉
        assert disk["2099-01-07"]["close"] == 11.0, disk["2099-01-07"]
        kinds = [e["kind"] for e in (flog.get(SYM) or {}).get("cache_changes") or []]
        assert "value_change" not in kinds and "source_change" not in kinds, kinds   # 新增日 = fill
        return {"days": sorted(disk)}


def test_g_lock_degrades_without_raising():
    with tempfile.TemporaryDirectory(prefix="bars-lock-g-") as td:
        _fresh(td)
        C.BASE = td
        os.makedirs(os.path.join(td, "state"), exist_ok=True)
        blocker = os.path.join(td, "state", ".bars_write.lock")
        with open(blocker, "w") as f:                                   # 锁「路径」是目录 → open 失败
            pass
        os.remove(blocker)
        os.makedirs(blocker)                                           # 目录占位：open(path,"a+") 抛 IsADirectoryError
        with M._bars_file_lock() as ok:
            assert ok is False, ok
        assert M._BARS_LOCK_STATS["degraded"] >= 1, M._BARS_LOCK_STATS
        return {"degraded": M._BARS_LOCK_STATS["degraded"]}


def test_h_reentrant_same_thread():
    with tempfile.TemporaryDirectory(prefix="bars-lock-h-") as td:
        _fresh(td)
        C.BASE = td
        with M._bars_file_lock() as a:
            with M._bars_file_lock() as b:
                assert a is True and b is True, (a, b)
        assert M._BARS_LOCK_STATS["reentrant"] == 1, M._BARS_LOCK_STATS
        assert M._BARS_LOCK_STATS["degraded"] == 0, M._BARS_LOCK_STATS
        # 取过锁的线程再取一次不阻塞、不降级
        with M._bars_file_lock() as c:
            assert c is True
        return {"stats": dict(M._BARS_LOCK_STATS)}


def test_i_per_symbol_locks_do_not_serialize():
    """标的锁只挡同一文件：A 标的持锁时，B 标的仍能立刻拿到锁。"""
    with tempfile.TemporaryDirectory(prefix="bars-lock-i-") as td:
        _fresh(td)
        C.BASE = td
        assert M._bars_lock_path("sh600001") != M._bars_lock_path("sh600002")
        assert M._bars_lock_path(None).endswith(".bars_write.lock")
        assert os.path.dirname(M._bars_lock_path("sh600001")).endswith(os.path.join("state", ".bars_locks"))
        held = threading.Event()
        release = threading.Event()
        got_b = []
        old_wait = M._BARS_LOCK_WAIT_S
        M._BARS_LOCK_WAIT_S = 0.5          # 若实现退化成全局锁，0.5s 拿不到 → 断言失败（不必等 30s）

        def holder():
            with M._bars_file_lock("sh600001"):
                held.set()
                release.wait(5)

        t = threading.Thread(target=holder)
        t.start()
        assert held.wait(5)
        try:
            with M._bars_file_lock("sh600002") as ok:
                got_b.append(ok)
        finally:
            release.set()
            t.join(5)
            M._BARS_LOCK_WAIT_S = old_wait
        assert got_b == [True], got_b
        # 同一标的则必须等：holder 持锁期间另一个线程在 0.3s 内拿不到
        held2 = threading.Event(); release2 = threading.Event(); res = []
        t2 = threading.Thread(target=lambda: (held2.set(), release2.wait(5)))
        t2.start(); held2.wait(5)
        try:
            with M._bars_file_lock("sh600001"):
                t3 = threading.Thread(target=lambda: res.append(_try_lock("sh600001")))
                t3.start(); t3.join(5)
                assert res == [False], res            # 0.3s 内没拿到 → 不阻塞别人、也没降级
        finally:
            release2.set(); t2.join(5)
        return {"different_symbol": True, "same_symbol_blocked": True}


def _try_lock(sym, wait=0.3):
    old = M._BARS_LOCK_WAIT_S
    M._BARS_LOCK_WAIT_S = wait
    try:
        with M._bars_file_lock(sym) as ok:
            return ok
    finally:
        M._BARS_LOCK_WAIT_S = old


_ORDER = r'''
import json, os, sys
sys.path.insert(0, %(src)r)
import common as C
import market as M
C.BASE = %(td)r
sym, tag, n, day = %(sym)r, %(tag)r, %(n)d, %(day)r
M._BARS_MEM.clear(); M._BARS_STAT.clear()
for i in range(n):
    with M._bars_file_lock(sym):
        bars = dict(M.load_local_bars(sym, use_mem=False))
        old = bars.get(day) or {}
        close = float(tag) + i / 100.0
        bars[day] = dict(old, ts=day, open=close, high=close, low=close, close=close,
                         volume=1000.0, prev_close=close, amount=None, src="d093",
                         sources={"price": "d093", "volume": "d093"})
        M.save_local_bars(sym, bars)
        M._append_journal_rows([{"day": day, "at": "x", "kind": "value_change", "symbol": sym,
                                 "from_src": "d093", "to_src": "d093",
                                 "previous_close": old.get("close"), "close": close}])
'''


def test_j_journal_order_matches_disk():
    """两进程并发改同一 (sym, day)：journal 最后一条的 close 必等于磁盘现值（合并与记账同临界区）。"""
    with tempfile.TemporaryDirectory(prefix="bars-lock-j-") as td:
        _fresh(td)
        C.BASE = td
        M.save_local_bars(SYM, {D: daily(D, 10.0)})
        procs = []
        for tag in (20, 30):
            code = _ORDER % {"src": BASE + "/src", "td": td, "sym": SYM, "tag": tag, "n": 30, "day": D}
            procs.append(subprocess.Popen([sys.executable, "-c", code], cwd=td))
        rcs = [p.wait() for p in procs]
        assert rcs == [0, 0], rcs
        disk = M.load_local_bars(SYM, use_mem=False)[D]["close"]
        j = [e for e in _journal(td) if e.get("day") == D and e.get("kind") == "value_change"]
        assert len(j) == 60, len(j)
        assert abs(float(j[-1]["close"]) - float(disk)) < 1e-9, (j[-1], disk)
        return {"rows": len(j), "disk": disk, "last_journal": j[-1]["close"]}


def test_k_assess_overwrite_is_journalled():
    """assess_ready_source 的整文件覆盖写：写值不变，但现在记账；且不重复追加。"""
    with tempfile.TemporaryDirectory(prefix="bars-lock-k-") as td:
        _fresh(td)
        C.BASE = td
        os.makedirs(os.path.join(td, "cache", "minute", D), exist_ok=True)
        syms = ["sh000300", "sh600001", "sh600002"]
        M.all_universe_symbols = lambda asof, cfg=None: syms[1:]
        M.sina_daily_from_minutes = lambda sym, day: None
        # 本地：sh600001 已有 d093/10.0（远端给 mkt/10.0 → 换源同值），sh600002 已有 d093/10.0
        # （远端给 mkt/12.0 → source_change），sh000300 本地没有（→ fill）
        M.save_local_bars("sh600001", {D: daily(D, 10.0, src="d093")})
        M.save_local_bars("sh600002", {D: daily(D, 10.0, src="d093")})
        M.save_local_bars("sh000300", {})

        def fetch(sym, start, end, cfg=None, timeout=0, include_d093=True):
            close = {"sh600001": 10.0, "sh600002": 12.0, "sh000300": 11.0}[sym]
            b = daily(D, close, src="mkt")
            return ({D: b}, {"selected": "mkt", "errors": {}}, {"mkt": {D: b}, "d093": {}})

        old = M.fetch_remote_pair
        M.fetch_remote_pair = fetch
        try:
            ok, info = M.assess_ready_source("mkt", D, CFG)
        finally:
            M.fetch_remote_pair = old
        # 写什么值一个字没变
        assert M.load_local_bars("sh600001", use_mem=False)[D]["src"] == "mkt"
        assert M.load_local_bars("sh600002", use_mem=False)[D]["close"] == 12.0
        assert M.load_local_bars("sh000300", use_mem=False)[D]["close"] == 11.0
        j = _journal(td)
        kinds = sorted((e["symbol"], e["kind"]) for e in j)
        assert kinds == [("sh000300", "fill"), ("sh600002", "source_change")], kinds     # 同值换源不写 journal
        assert all("_journaled" not in e for e in j), j                                  # 内部标记不落盘
        h = json.load(open(os.path.join(td, "state", "sources_health.json"), encoding="utf-8"))
        g = h["cache_guard"]
        assert g["last_batch_events"] == 3, g                                          # fill + source_change + same_value
        assert g["same_value_source_changes_total"] == 1, g
        assert h["selected_sources"]["sh600002"][D] == "mkt" and h["selected_sources"]["sh000300"][D] == "mkt"
        assert "bars_write_lock" in g, g
        return {"journal": kinds, "cache_guard_events": g["last_batch_events"]}


def test_l_update_one_symbol_journals_once():
    """_update_one_symbol 在标的锁内已追加 journal；ensure_bars 的 _record_cache_events 不再重复写。"""
    with tempfile.TemporaryDirectory(prefix="bars-lock-l-") as td:
        _fresh(td)
        C.BASE = td
        # 本地已有 end 日（d093/10.0）但缺 need_start → 触发取数；远端给 mkt/12.0 → source_change
        M.save_local_bars(SYM, {"2099-01-05": daily("2099-01-05", 10.0, src="d093"),
                             "2099-01-07": daily("2099-01-07", 10.0, src="d093")})

        def fetch(sym, start, end, cfg=None, timeout=20, include_d093=True):
            b = daily(end, 12.0, src="mkt")                    # 换源且值不同 → source_change
            return ({end: b}, {"selected": "mkt", "errors": {}}, {"mkt": {end: b}, "d093": {}})

        old = M.fetch_remote_pair
        M.fetch_remote_pair = fetch
        try:
            out = M.ensure_bars([SYM], "2099-01-01", "2099-01-07", cfg=CFG, force=True)
        finally:
            M.fetch_remote_pair = old
        assert out[SYM]["2099-01-07"]["close"] == 12.0
        j = _journal(td)
        assert len(j) == 1 and j[0]["kind"] == "source_change" and j[0]["symbol"] == SYM, j
        flog = json.load(open(os.path.join(td, "state", "bars_fetch_log.json"), encoding="utf-8"))[SYM]
        assert all("_journaled" not in e for e in flog["cache_changes"]), flog["cache_changes"]
        h = json.load(open(os.path.join(td, "state", "sources_health.json"), encoding="utf-8"))
        assert h["cache_guard"]["last_batch_events"] == 1, h["cache_guard"]
        return {"journal_rows": len(j)}


def _req_start_probe_end(local_bars, need_start, end, cfg=None, index_bars=None):
    """同 _req_start_probe，但允许指定 end（区分 12 天尾部窗口与整表）。"""
    with tempfile.TemporaryDirectory(prefix="bars-lock-m2-") as td:
        _fresh(td)
        C.BASE = td
        M._HISTORY_FLOOR_CACHE.clear()
        if index_bars:
            M.save_local_bars("sh000300", dict(index_bars))
        M.save_local_bars(SYM, dict(local_bars))
        seen = []

        def fetch(sym, start, end_, cfg=None, timeout=20, include_d093=True):
            seen.append(start)
            return ({}, {"selected": "none", "errors": {}}, {"d093": {}, "mkt": {}})

        old = M.fetch_remote_pair
        M.fetch_remote_pair = fetch
        try:
            M._update_one_symbol(SYM, need_start, end, cfg or CFG, force=True, fetch_log={})
        finally:
            M.fetch_remote_pair = old
            M._HISTORY_FLOOR_CACHE.clear()
        return seen[0] if seen else None


def _req_start_probe(local_bars, need_start, cfg=None, index_bars=None):
    """跑一次 _update_one_symbol，返回远端实际收到的 start（None=没抓）。只读 tmpdir。"""
    with tempfile.TemporaryDirectory(prefix="bars-lock-m-") as td:
        _fresh(td)
        C.BASE = td
        M._HISTORY_FLOOR_CACHE.clear()
        if index_bars:
            M.save_local_bars("sh000300", dict(index_bars))
        M.save_local_bars(SYM, dict(local_bars))
        seen = []

        def fetch(sym, start, end, cfg=None, timeout=20, include_d093=True):
            seen.append(start)
            return ({}, {"selected": "none", "errors": {}}, {"d093": {}, "mkt": {}})

        old = M.fetch_remote_pair
        M.fetch_remote_pair = fetch
        try:
            M._update_one_symbol(SYM, need_start, "2099-01-07", cfg or CFG, force=True, fetch_log={})
        finally:
            M.fetch_remote_pair = old
            M._HISTORY_FLOOR_CACHE.clear()
        return seen[0] if seen else None


def test_m_history_from_first_trading_day_no_full_refetch():
    """缓存已从 need_start 之后的首个交易日开始 → 不得整表重抓，只抓 12 天尾部窗口。

    对照：旧判定 min(local) > need_start 对这种缓存恒成立 → 每次都整表重抓（生产 200/200，
    因为 history_start=2017-01-01 是周日）。夹具：need_start=2099-01-01（周日），首交易日 01-02；
    本地 01-02..02-19 已有，远端到 03 月底 → 期望请求 start 落在 02-07 附近（02-19 往前 12 天），
    而不是 need_start。若夹具的尾部窗口被 max() 夹回 need_start 就区分不出，所以本地要够长。
    """
    import datetime as _dt
    d0 = _dt.date(2099, 1, 2)
    days = [(d0 + _dt.timedelta(days=i)).isoformat() for i in range(60) if (d0 + _dt.timedelta(days=i)).weekday() < 5]
    idx = {d: daily(d) for d in days}
    local = {d: daily(d) for d in days if d < "2099-02-20"}           # 本地到 02-19，远端到 03 月底
    end = days[-1]
    req = _req_start_probe_end(local, "2099-01-01", end, index_bars=idx)
    assert req is not None and req > "2099-01-15", req                 # 尾部窗口（02-07 附近），不是 need_start
    return {"req_start": req, "end": end, "floor": M._history_floor("2099-01-01", CFG)}


def test_n_missing_early_history_still_full_refetch():
    """缓存确实缺 need_start 之后的早期交易日 → 仍整表重抓（少抓的回归面必须守住）。"""
    idx = {f"2099-01-{d:02d}": daily(f"2099-01-{d:02d}") for d in (2, 3, 4, 5, 6, 7)}
    local = {f"2099-01-{d:02d}": daily(f"2099-01-{d:02d}") for d in (5,)}       # 从 01-05 才有，缺 01-02..01-04
    req = _req_start_probe(local, "2099-01-01", index_bars=idx)
    assert req == "2099-01-01", req
    return {"req_start": req}


def test_o_no_index_calendar_keeps_old_behaviour():
    """指数日历取不到 → 下界回退为 need_start（旧行为：宁可多抓，不少抓）。"""
    local = {f"2099-01-{d:02d}": daily(f"2099-01-{d:02d}") for d in (2, 3, 4, 5)}
    req = _req_start_probe(local, "2099-01-01", index_bars=None)                   # 没有指数缓存
    assert req == "2099-01-01", req
    return {"req_start": req}


def test_p_allow_net_false_leaves_no_lock_files():
    """7658f9b 钉住：ensure_bars(allow_net=False、本地齐全、什么都没变) 不在生产 state 留锁文件。

    a1de mail#5414 N3：变异 dirty=True（回退到 8e63b8a 无条件取全局锁）此前所有回归 rc=0。
    这里同时断言：① 没抓网；② flog 文件没被写；③ state/.bars_write.lock 与 state/.bars_locks/ 都不存在。
    """
    with tempfile.TemporaryDirectory(prefix="bars-lock-p-") as td:
        _fresh(td)
        C.BASE = td
        M._HISTORY_FLOOR_CACHE.clear()
        idx = {f"2099-01-{d:02d}": daily(f"2099-01-{d:02d}") for d in (2, 3, 4, 5, 6, 7)}
        local = {f"2099-01-{d:02d}": daily(f"2099-01-{d:02d}") for d in (2, 3, 4, 5, 6, 7)}
        M.save_local_bars("sh000300", idx)
        M.save_local_bars(SYM, local)
        seen = []

        def fetch(*a, **kw):
            seen.append(a)
            return ({}, {"selected": "none", "errors": {}}, {"d093": {}, "mkt": {}})

        old = M.fetch_remote_pair
        M.fetch_remote_pair = fetch
        try:
            out = M.ensure_bars([SYM], "2099-01-01", "2099-01-07", cfg=CFG, allow_net=False)
        finally:
            M.fetch_remote_pair = old
            M._HISTORY_FLOOR_CACHE.clear()
        assert not seen, seen                                               # ① 没抓网
        assert sorted(out[SYM]) == sorted(local), sorted(out[SYM])
        assert not os.path.exists(os.path.join(td, "state", "bars_fetch_log.json")), "flog 不该被写"   # ②
        assert not os.path.exists(os.path.join(td, "state", ".bars_write.lock"))          # ③
        assert not os.path.exists(os.path.join(td, "state", ".bars_locks"))
        return {"locks_left": 0}


def test_q_same_value_tolerance_abs_floor():
    """a1de mail#5577 D5：同值容差绝对底 1e-3（覆盖两源舍入上界）。

    对照：旧 max(1e-4, 1e-7×level) 对指数 3,985.80 是 4e-4 → 两源舍入差（如 3985.80 vs 3985.7988、
    4310.2765 vs 4310.277）判「非同值」→ 换源写 journal。现在同值。真实分歧 0.01（个股 1 分跳、
    指数 0.01 点）仍是非同值。
    """
    tol = M._same_bar_value
    assert not tol(3985.80, 3985.7988), "差 1.2e-3（> 1e-3 底）应为非同值"
    assert tol(3985.80, 3985.7996)                                       # 差 4e-4：旧临界，现同值
    assert tol(3985.80, 3985.8004)
    assert tol(4310.2765, 4310.277), "生产实测样本（差 5e-4）应为同值"
    assert not tol(10.0, 10.01) and not tol(3985.80, 3985.79)             # 真实分歧仍非同值
    # U（e62e mail#5664）：容差是**绝对**底 1e-3，不是相对 1e-3×|a|。个股 1 分跳（绝对差 0.01）
    # 在任何价位都非「同值」——47.05/47.04 相对差 2.1e-4 但绝对差 0.01 > 1e-3 → 仍进 journal；
    # 若改成相对公式 max(1e-3*|a|,0.005)，47.05/47.04 与 1568.0/1568.01 都会被吞（本回归钉死不改）。
    assert not tol(47.05, 47.04), "sh600309 2018-08-06 1 分跳：绝对差 0.01 非「同值」"
    assert not tol(64.87, 64.88) and not tol(11.27, 11.26) and not tol(1568.0, 1568.01)
    assert not tol(1568.0, 1569.5), "高价股 1.5 元差绝非「同值」"
    assert tol(47.05, 47.0495), "绝对差 5e-4 ≤ 1e-3 仍判同值（与指数舍入同档）"
    assert tol(10.0, 10.0 + 5e-5) and tol(0.0, 0.0)                        # 低价股小噪声仍同值
    # 末端到末端：_merge_cache_bar 同源同值 → refresh（不写 journal）；换源同值 → same_value_source_change
    with tempfile.TemporaryDirectory(prefix="bars-lock-q-") as td:
        _fresh(td)
        C.BASE = td
        M._HISTORY_FLOOR_CACHE.clear()
        try:
            local = {D: daily(D, close=4310.2765, volume=1.0e8, src="mkt")}
            ev = M._merge_cache_bar(local, D, daily(D, close=4310.277, volume=1.0e8, src="d093"), at="t")
            assert ev["kind"] == "same_value_source_change" and local[D]["src"] == "mkt", ev
            ev = M._merge_cache_bar(local, D, daily(D, close=4310.2765, volume=1.0e8 + 1, src="mkt"), at="t")
            assert ev["kind"] == "refresh", ev
            ev = M._merge_cache_bar(local, D, daily(D, close=4310.26, volume=1.0e8, src="d093"), at="t")
            assert ev["kind"] == "source_change" and local[D]["src"] == "d093", ev
        finally:
            M._HISTORY_FLOOR_CACHE.clear()
    return {"abs_floor": 1e-3}


def test_r_floor_cache_key_includes_base():
    """a1de mail#5577 D6：_HISTORY_FLOOR_CACHE 键含 C.BASE。

    对照：旧键只有 (need_start, index_symbol)。同进程先在无指数缓存的 BASE 下求得 need_start，
    换到有指数缓存的 BASE 后仍命中旧键 → floor 错。test_bars_write_lock 每次清缓存掩盖了它。
    """
    with tempfile.TemporaryDirectory(prefix="bars-lock-r1-") as td1, \
            tempfile.TemporaryDirectory(prefix="bars-lock-r2-") as td2:
        _fresh(td1); _fresh(td2)
        old_base = C.BASE
        M._HISTORY_FLOOR_CACHE.clear()
        try:
            C.BASE = td1                                              # 无指数缓存
            f1 = M._history_floor("2099-01-01", CFG)
            C.BASE = td2                                              # 指数从 2099-01-02 起
            os.makedirs(os.path.join(td2, "cache", "bars"), exist_ok=True)
            M.save_local_bars("sh000300", {d: daily(d) for d in ("2099-01-02", "2099-01-03")})
            f2 = M._history_floor("2099-01-01", CFG)
            assert f1 == "2099-01-01" and f2 == "2099-01-02", (f1, f2)
        finally:
            C.BASE = old_base
            M._HISTORY_FLOOR_CACHE.clear()
    return {"no_calendar": f1, "with_calendar": f2}


def test_s_floor_not_before_need_start():
    """a1de mail#5577 F2：need_start 晚于指数缓存末日 / 与指数日历不相交时 floor 回退 need_start。

    对照：旧实现 dates=sorted(k for k in loc if k >= need_start) 取 dates[0]，当指数缓存里没有任何
    ≥ need_start 的日子时 dates 为空 → 回退 need_start（原本就对）；但 need_start 早于指数首日
    （如传 2015-01-01 而指数缓存从 2017 起）时 floor=2017-01-03 是**正确**的：指数首日就是
    「可达的首个交易日」，2015–2017 的空档是日历本身没有，不是本地缺口。这里钉住三点：
      ① need_start 晚于指数末日 → floor=need_start；
      ② need_start 早于指数首日 → floor=指数首日（不是 need_start）；
      ③ 端到端：本地从指数首日起、need_start 更早 → min(local)=指数首日 ≤ floor → 只走尾部，不整表。
    """
    with tempfile.TemporaryDirectory(prefix="bars-lock-s-") as td:
        _fresh(td)
        C.BASE = td
        M._HISTORY_FLOOR_CACHE.clear()
        try:
            M.save_local_bars("sh000300", {d: daily(d) for d in ("2017-01-03", "2017-01-04", "2017-01-05")})
            f_late = M._history_floor("2020-01-01", CFG)                          # ① 晚于指数末日
            f_early = M._history_floor("2015-01-01", CFG)                         # ② 早于指数首日
            f_prod = M._history_floor("2017-01-01", CFG)                          # 生产口径
            assert f_late == "2020-01-01", f_late
            assert f_early == "2017-01-03", f_early
            assert f_prod == "2017-01-03", f_prod
            # ③ 端到端：本地从指数首日起、need_start=2015、end 晚于本地末日 → min(local)=2017-01-03 == floor
            #    → 不整表，只抓 12 天尾部窗口（2016-12-25 附近），而不是从 2015 起。
            local = {d: daily(d) for d in ("2017-01-03", "2017-01-04", "2017-01-05", "2017-01-06")}
            req = _req_start_probe_end(local, "2015-01-01", "2017-01-20",
                                       index_bars={d: daily(d) for d in ("2017-01-03", "2017-01-04", "2017-01-05")})
            assert req is not None and req >= "2016-12-25", req                   # 尾部窗口，不是 2015
        finally:
            M._HISTORY_FLOOR_CACHE.clear()
    return {"need_2020": f_late, "need_2015": f_early, "need_2017": f_prod, "req_start": req}


def test_t_floor_read_failure_not_cached():
    """a1de mail#5577 F3：指数日历读失败 → 返回 need_start 且**不缓存**；之后日历恢复能算出真 floor。"""
    with tempfile.TemporaryDirectory(prefix="bars-lock-t-") as td:
        _fresh(td)
        C.BASE = td
        M._HISTORY_FLOOR_CACHE.clear()
        try:
            real_load = M.load_local_bars

            def _throw(*a, **k):
                raise OSError("disk")
            M.load_local_bars = _throw
            f = M._history_floor("2099-01-01", CFG)
            assert f == "2099-01-01", f
            assert not M._HISTORY_FLOOR_CACHE, M._HISTORY_FLOOR_CACHE     # 没缓存
            M.load_local_bars = real_load
            M.save_local_bars("sh000300", {d: daily(d) for d in ("2099-01-02", "2099-01-03")})
            f2 = M._history_floor("2099-01-01", CFG)
            assert f2 == "2099-01-02", f2
        finally:
            M.load_local_bars = real_load
            M._HISTORY_FLOOR_CACHE.clear()
    return {"fail": f, "recovered": f2}


def test_v_narrow_window_then_normal_window_is_visible():
    """e62e mail#5726 §三：生产 sh600309 2018-08-06 的丢更新不是 12:58 整表重抓，而是 07:54 同批并发——
    并发线程（该批 raw.d093 空 → 历史日换 mkt，a1de mail#5901）在**本线程取数期间**把 mkt/47.05 落盘；本线程（d093 优先）
    若用取数前旧快照（d093/47.04）合并 d093/47.04 → refresh 静默盖回、无 journal 行（锁前实况）。
    锁后：锁内重读拿到 mkt/47.05 → 必须记 source_change mkt→d093（journal + cache_changes 可见），磁盘末值 == journal 末行。"""
    with tempfile.TemporaryDirectory(prefix="bars-lock-v-") as td:
        _fresh(td)
        C.BASE = td
        HIST = "2099-01-05"                      # 历史日（< end），正常窗口里 d093 优先
        M.save_local_bars(SYM, {HIST: daily(HIST, 47.04, src="d093")})
        path = os.path.join(td, "cache", "bars", f"{SYM}.json")
        old = M.fetch_remote_pair

        def fetch(sym, start, end, cfg=None, timeout=20, include_d093=True):
            assert end == "2099-01-07", (start, end)
            # 模拟「取数期间」并发线程（该批 raw.d093 空 → 历史日换 mkt）整文件写回 mkt/47.05 并落 journal
            d = json.load(open(path, encoding="utf-8"))
            d["bars"][HIST] = daily(HIST, 47.05, src="mkt")
            C.atomic_write_json(path, d)
            M._append_journal_rows([{"day": HIST, "at": "2099-01-01T00:00:00", "kind": "source_change", "symbol": sym,
                                     "from_src": "d093", "to_src": "mkt", "previous_close": 47.04, "close": 47.05}])
            return ({"2099-01-07": daily("2099-01-07", 11.0, src="d093"), HIST: daily(HIST, 47.04, src="d093")},
                    {"selected": "d093", "errors": {}},
                    {"d093": {HIST: daily(HIST, 47.04, src="d093"), "2099-01-07": daily("2099-01-07", 11.0, src="d093")},
                     "mkt": {}})
        M.fetch_remote_pair = fetch
        try:
            flog = {}
            M._update_one_symbol(SYM, "2099-01-01", "2099-01-07", CFG, force=True, fetch_log=flog)
            disk = M.load_local_bars(SYM, use_mem=False)[HIST]
            assert disk["src"] == "d093" and disk["close"] == 47.04, disk          # 最终值 d093 优先（历史日）没错
            chg = [e for e in flog[SYM]["cache_changes"] if e.get("day") == HIST and e.get("kind") != "protected_official"]
            # 关键：这次覆盖必须**可见**——锁内重读看到 mkt/47.05 → source_change mkt→d093，而不是 refresh 静默
            assert [e["kind"] for e in chg] == ["source_change"], chg
            assert (chg[0]["from_src"], chg[0]["to_src"], chg[0].get("previous_close"), chg[0].get("close")) == ("mkt", "d093", 47.05, 47.04), chg
            j = [e for e in _journal(td) if e.get("day") == HIST and e.get("kind") == "source_change"]
            got = [(e["from_src"], e["to_src"], e.get("close")) for e in j]
            assert got == [("d093", "mkt", 47.05), ("mkt", "d093", 47.04)], got      # 并发者的行 + 本线程的行，顺序 = 真实合并顺序
            assert abs(float(j[-1]["close"]) - float(disk["close"])) < 1e-9, (j[-1], disk)   # journal 末行 == 磁盘
        finally:
            M.fetch_remote_pair = old
    return {"journal": got, "disk": (disk["src"], disk["close"])}

def test_w_d093_empty_batch_multi_day_flip_then_restore():
    """a1de mail#5901：多日同秒 d093→mkt 的触发是 raw.d093 当批空，不是窄窗口 end。
    钉住：① d093 空 → 窗口内所有 d093≠mkt 的日子同秒换 mkt（end 逻辑最多换 1 天）；② 每行 source_change 带
    batch_errors（事后从 journal 可见「那批 d093 空过」）；③ d093 恢复 → 换回 d093，journal 两段都在、磁盘==末行；
    ④ 正常批（errors 空）的行不带 batch_errors。"""
    with tempfile.TemporaryDirectory(prefix="bars-lock-w-") as td:
        _fresh(td)
        C.BASE = td
        H1, H2, H3 = "2099-01-05", "2099-01-06", "2099-01-07"   # 历史日；H1/H2 两源差 1 分，H3 同值
        END = "2099-01-20"
        M.save_local_bars(SYM, {H1: daily(H1, 10.01, src="d093"), H2: daily(H2, 10.01, src="d093"),
                                H3: daily(H3, 10.5, src="d093")})
        raw_mkt = {H1: daily(H1, 10.02, src="mkt"), H2: daily(H2, 10.02, src="mkt"),
                   H3: daily(H3, 10.5, src="mkt"), END: daily(END, 11.0, src="mkt")}
        raw_d093 = {H1: daily(H1, 10.01, src="d093"), H2: daily(H2, 10.01, src="d093"),
                    H3: daily(H3, 10.5, src="d093"), END: daily(END, 11.0, src="d093")}
        old = M.fetch_remote_pair
        try:
            def fetch_empty(sym, start, end, cfg=None, timeout=20, include_d093=True):
                merged = M._merge_source_maps(raw_mkt, {}, "mkt", "d093", end)
                return merged, {"selected": "mkt", "errors": {"d093": "TimeoutError: timed out"}}, {"mkt": raw_mkt, "d093": {}}
            M.fetch_remote_pair = fetch_empty
            flog = {}
            M._update_one_symbol(SYM, "2099-01-01", END, CFG, force=True, fetch_log=flog, allow_sina_fill=False)
            chg = [e for e in flog[SYM]["cache_changes"] if e.get("kind") == "source_change"]
            got = [(e["day"], e["from_src"], e["to_src"], e.get("close")) for e in chg]
            assert got == [(H1, "d093", "mkt", 10.02), (H2, "d093", "mkt", 10.02)], got       # 多日、同一次合并
            assert len({e["at"] for e in chg}) == 1, chg                                           # 同秒
            assert all(e.get("batch_errors") == {"d093": "TimeoutError: timed out"} for e in chg), chg
            assert flog[SYM]["errors"] == {"d093": "TimeoutError: timed out"}
            # a1de mail#6267 C（M4u）：同批的 same_value_source_change（H3 两源同值）永不带 batch_errors——
            # 否则标注会漏进 flog.cache_changes / cache_guard 的 same_value 计数（别的读者看得见）。
            sv = [e for e in flog[SYM]["cache_changes"] if e.get("kind") == "same_value_source_change"]
            assert [e["day"] for e in sv] == [H3] and all("batch_errors" not in e for e in sv), sv
            disk = M.load_local_bars(SYM, use_mem=False)
            assert disk[H1]["src"] == "mkt" and disk[H1]["close"] == 10.02

            def fetch_ok(sym, start, end, cfg=None, timeout=20, include_d093=True):
                merged = M._merge_source_maps(raw_mkt, raw_d093, "mkt", "d093", end)
                return merged, {"selected": "d093+mkt", "errors": {}}, {"mkt": raw_mkt, "d093": raw_d093}
            M.fetch_remote_pair = fetch_ok
            M._FETCHED_TAIL.clear()
            flog = {}
            M._update_one_symbol(SYM, "2099-01-01", END, CFG, force=True, fetch_log=flog, allow_sina_fill=False)
            chg2 = [e for e in flog[SYM]["cache_changes"] if e.get("kind") == "source_change"]
            got2 = [(e["day"], e["from_src"], e["to_src"], e.get("close")) for e in chg2]
            assert got2 == [(H1, "mkt", "d093", 10.01), (H2, "mkt", "d093", 10.01)], got2     # 恢复换回（可见）
            assert all("batch_errors" not in e for e in chg2), chg2                             # 正常批零字节
            disk = M.load_local_bars(SYM, use_mem=False)
            assert disk[H1]["src"] == "d093" and disk[H1]["close"] == 10.01
            j = [e for e in _journal(td) if e.get("day") in (H1, H2) and e.get("kind") == "source_change"]
            assert [(e["from_src"], e["to_src"]) for e in j] == [("d093", "mkt"), ("d093", "mkt"), ("mkt", "d093"), ("mkt", "d093")], j
            assert all(e.get("batch_errors") for e in j[:2]) and all("batch_errors" not in e for e in j[2:]), j
            assert abs(float(j[-1]["close"]) - float(disk[j[-1]["day"]]["close"])) < 1e-9
        finally:
            M.fetch_remote_pair = old
    return {"flip": got, "restore": got2, "journal_rows": len(j)}


def test_w2_batch_errors_kinds_source_upgrade_and_value_change():
    """a1de mail#5957 C（其 V3 收编）：W 只钉 source_change；batch_errors 在另外两种可达 kind 上也要带。

    M4（batch_errors 只挂 source_change）在 W+X/X2 下存活 → 本用例必 rc=1 抓住：
      Y1 尾部日本地 d093、d093 当批空 → mkt 同值受控升级 source_upgrade（tail_day_source_preferred_upgrade）；
      Y2 同源 mkt→mkt 上游回改值 value_change（d093 当批空）；
      Z1/Z2 正常批（errors 空）同两条路径不带 batch_errors（零字节）。
    两条路径在 d093 空批下真实可达（生产 01-01 23:36 sh600011 / 23:36 sh600276 / 23:44 sh601166 即 Y1 型混合签名）。
    """
    H1, END = "2099-01-05", "2099-01-20"
    ERR = {"d093": "TimeoutError: timed out"}

    def _run(td, local, raw_mkt, raw_d093, errors):
        _fresh(td)
        C.BASE = td
        M.save_local_bars(SYM, local)
        old = M.fetch_remote_pair
        try:
            def fetch(sym, start, end_, cfg=None, timeout=20, include_d093=True):
                merged = M._merge_source_maps(raw_mkt, raw_d093, "mkt", "d093", end_)
                return merged, {"selected": "mkt" if not raw_d093 else "d093+mkt", "errors": errors}, \
                       {"mkt": raw_mkt, "d093": raw_d093}
            M.fetch_remote_pair = fetch
            flog = {}
            M._update_one_symbol(SYM, "2099-01-01", END, CFG, force=True, fetch_log=flog, allow_sina_fill=False)
        finally:
            M.fetch_remote_pair = old
        return flog[SYM], M.load_local_bars(SYM, use_mem=False), _journal(td)

    # Y1 尾部日 source_upgrade（d093 空，mkt 同值）
    def y1(errors):
        with tempfile.TemporaryDirectory(prefix="bars-lock-w2-y1-") as td:
            local = {H1: daily(H1, 10.5, src="d093"), END: daily(END, 11.0, src="d093")}
            raw_mkt = {H1: daily(H1, 10.5, src="mkt"), END: daily(END, 11.0, src="mkt")}
            fl, disk, j = _run(td, local, raw_mkt, {}, errors)
            ev = [e for e in fl["cache_changes"] if e.get("day") == END]
            return {"kinds": [e.get("kind") for e in ev], "has_be": ["batch_errors" in e for e in ev],
                    "journal": [(e.get("kind"), "batch_errors" in e) for e in j if e.get("day") == END],
                    "disk_src": disk[END]["src"]}

    # Y2 同源 mkt→mkt value_change
    def y2(errors):
        with tempfile.TemporaryDirectory(prefix="bars-lock-w2-y2-") as td:
            local = {H1: daily(H1, 10.0, src="mkt"), END: daily(END, 11.0, src="mkt")}
            raw_mkt = {H1: daily(H1, 10.3, src="mkt"), END: daily(END, 11.0, src="mkt")}
            fl, disk, j = _run(td, local, raw_mkt, {}, errors)
            ev = [e for e in fl["cache_changes"] if e.get("day") == H1]
            return {"kinds": [e.get("kind") for e in ev], "has_be": ["batch_errors" in e for e in ev],
                    "journal": [(e.get("kind"), "batch_errors" in e) for e in j if e.get("day") == H1]}

    r_y1 = y1(ERR)
    assert r_y1["kinds"] == ["source_upgrade"], r_y1
    assert r_y1["has_be"] == [True], r_y1
    assert r_y1["journal"] == [("source_upgrade", True)], r_y1
    assert r_y1["disk_src"] == "mkt", r_y1
    r_y2 = y2(ERR)
    assert r_y2["kinds"] == ["value_change"], r_y2
    assert r_y2["has_be"] == [True], r_y2
    assert r_y2["journal"] == [("value_change", True)], r_y2
    r_z1 = y1({})
    assert r_z1["kinds"] == ["source_upgrade"] and r_z1["has_be"] == [False], r_z1
    assert r_z1["journal"] == [("source_upgrade", False)], r_z1
    r_z2 = y2({})
    assert r_z2["kinds"] == ["value_change"] and r_z2["has_be"] == [False], r_z2
    assert r_z2["journal"] == [("value_change", False)], r_z2
    return {"y1": r_y1, "y2": r_y2, "z1": r_z1, "z2": r_z2}


def test_w3_fill_rows_never_carry_batch_errors():
    """a1de mail#6074 C：M4d「`if batch_errors:`」（不筛 kind）在 W/W2/X/X2 下存活——fill 行会带 batch_errors。
    01-04 settle 首日 ~201 条 fill 正是最容易暴露的地方；本用例把白名单的另一侧钉住：
      F1 本地空、d093 当批超时 → mkt 行 fill（不带）；
      F2 本地有 H1（mkt 同值）、end 日缺、d093 当批超时 → end 日 fill（不带）；同批 H1 mkt→mkt 改值 value_change（带）。
    变异 M4d（去 kind 筛选）→ 必 rc=1。"""
    H1, END = "2099-01-05", "2099-01-20"
    ERR = {"d093": "TimeoutError: timed out"}

    def _run(local, raw_mkt):
        with tempfile.TemporaryDirectory(prefix="bars-lock-w3-") as td:
            _fresh(td)
            C.BASE = td
            M.save_local_bars(SYM, local)
            old = M.fetch_remote_pair
            try:
                def fetch(sym, start, end_, cfg=None, timeout=20, include_d093=True):
                    merged = M._merge_source_maps(raw_mkt, {}, "mkt", "d093", end_)
                    return merged, {"selected": "mkt", "errors": ERR}, {"mkt": raw_mkt, "d093": {}}
                M.fetch_remote_pair = fetch
                flog = {}
                M._update_one_symbol(SYM, "2099-01-01", END, CFG, force=True, fetch_log=flog, allow_sina_fill=False)
            finally:
                M.fetch_remote_pair = old
            return flog[SYM], _journal(td)

    fl, j = _run({}, {END: daily(END, 11.0, src="mkt")})
    ev = [(e.get("kind"), "batch_errors" in e) for e in fl["cache_changes"]]
    assert ev == [("fill", False)], ev
    assert [(e.get("kind"), "batch_errors" in e) for e in j] == [("fill", False)], j
    fl, j = _run({H1: daily(H1, 10.0, src="mkt")},
                 {H1: daily(H1, 10.3, src="mkt"), END: daily(END, 11.0, src="mkt")})
    by_day = {e.get("day"): (e.get("kind"), "batch_errors" in e) for e in fl["cache_changes"]}
    assert by_day == {H1: ("value_change", True), END: ("fill", False)}, by_day
    jby = {e.get("day"): (e.get("kind"), "batch_errors" in e) for e in j}
    assert jby == by_day, (jby, by_day)
    return {"f1": ev, "f2": by_day}


def test_w4_assess_path_carries_batch_errors():
    """a1de mail#6074 B 次生：assess_ready_source 的 journal 行也要带当批 batch_errors（同一白名单）。
      A 超时批（errors.d093）：sh600002 本地 d093/10 → 远端 mkt/12 → source_change 带；sh600001 d093/10 → mkt/10 同值
        → same_value 不进 journal 也不带；sh000300 本地空 → fill 不带；sh600003 mkt/10 → mkt/10.2 → value_change 带。
      B 正常批（errors 空）：同三条路径不带。写什么值一个字不变（test_k 已钉，这里顺带核）。"""
    def _run(errors):
        with tempfile.TemporaryDirectory(prefix="bars-lock-w4-") as td:
            _fresh(td)
            C.BASE = td
            os.makedirs(os.path.join(td, "cache", "minute", D), exist_ok=True)
            syms = ["sh600001", "sh600002", "sh600003"]
            M.all_universe_symbols = lambda asof, cfg=None: syms
            M.sina_daily_from_minutes = lambda sym, day: None
            M.save_local_bars("sh600001", {D: daily(D, 10.0, src="d093")})
            M.save_local_bars("sh600002", {D: daily(D, 10.0, src="d093")})
            M.save_local_bars("sh600003", {D: daily(D, 10.0, src="mkt")})
            M.save_local_bars("sh000300", {})
            closes = {"sh600001": 10.0, "sh600002": 12.0, "sh600003": 10.2, "sh000300": 11.0}

            def fetch(sym, start, end, cfg=None, timeout=0, include_d093=True):
                b = daily(D, closes[sym], src="mkt")
                return ({D: b}, {"selected": "mkt", "errors": dict(errors)}, {"mkt": {D: b}, "d093": {}})
            old = M.fetch_remote_pair
            M.fetch_remote_pair = fetch
            try:
                ok, info = M.assess_ready_source("mkt", D, CFG)
            finally:
                M.fetch_remote_pair = old
            j = _journal(td)
            return ({e["symbol"]: (e["kind"], "batch_errors" in e) for e in j},
                    {s: ((M.load_local_bars(s, use_mem=False).get(D) or {}).get("close")) for s in ["sh600001", "sh600002", "sh600003", "sh000300"]},
                    ok)
    ja, va, oka = _run({"d093": "TimeoutError: x"})
    assert ja == {"sh600002": ("source_change", True), "sh600003": ("value_change", True), "sh000300": ("fill", False)}, ja
    jb, vb, okb = _run({})
    assert jb == {"sh600002": ("source_change", False), "sh600003": ("value_change", False), "sh000300": ("fill", False)}, jb
    assert va == vb == {"sh600001": 10.0, "sh600002": 12.0, "sh600003": 10.2, "sh000300": 11.0}, (va, vb)
    assert oka == okb == False
    return {"timeout_batch": ja, "clean_batch": jb, "values": va}


def test_w5_assess_batch_errors_come_from_this_batch_not_process_global():
    """a1de mail#6267 B：assess 的 batch_errors 原来在写入循环里读进程级 `_LAST_FETCH[sym]`——同进程另一线程
    （settle 的 ensure_bars / 第二个 assess）在本批写入途中覆盖该键 → 正常批的行被标上别批的 batch_errors
    （假阳性）、超时批的行丢掉自己的（假阴性）。修法：取数循环把本批 summary 存进局部 dict，写入循环只读它。
    确定性编排（不靠 sleep 碰运气）：B=正常批先写 10 行 → 放行 A=超时批的取数并等它把 _LAST_FETCH 全覆盖
    → B 继续写。641cf94 下 B 行带 batch_errors（必红）；修后 B 行不带、A 行带。"""
    D5 = "2099-01-20"
    NSYM = 12
    SYMS5 = [f"sh60{i:04d}" for i in range(NSYM)]
    SIG = {"A": {"d093": "TimeoutError: A-batch"}, "B": {}}
    CLOSE = {"A": 12.0, "B": 13.0}
    CALLER = {}

    from concurrent.futures import ThreadPoolExecutor as _TPE

    class Pool2(_TPE):
        def __init__(self, max_workers=None, *a, **k):
            k.setdefault("thread_name_prefix", "batch" + CALLER[threading.get_ident()])
            super().__init__(max_workers, *a, **k)

    def _batch_of_pool_thread():
        n = threading.current_thread().name.split("_")[0]
        return n[5:] if n.startswith("batch") else None

    with tempfile.TemporaryDirectory(prefix="bars-lock-w5-") as td:
        _fresh(td)
        C.BASE = td
        os.makedirs(os.path.join(td, "cache", "minute", D5), exist_ok=True)
        M.all_universe_symbols = lambda asof, cfg=None: list(SYMS5)
        M.sina_daily_from_minutes = lambda sym, day: None
        for s in SYMS5:
            M.save_local_bars(s, {D5: daily(D5, 10.0, src="d093")})
        M.save_local_bars("sh000300", {})
        lock = threading.Lock()
        release = threading.Event()
        other_done = threading.Event()
        n_fetch = collections.Counter()
        n_cls = collections.Counter()

        def fetch(sym, start, end, cfg=None, timeout=0, include_d093=True):
            t = _batch_of_pool_thread()
            if t == "A":
                release.wait(20)
            b = daily(D5, CLOSE[t], src="mkt")
            with lock:
                n_fetch[t] += 1
                if t == "A" and n_fetch[t] >= NSYM + 1:
                    other_done.set()
            return ({D5: b}, {"selected": "mkt", "errors": dict(SIG[t])}, {"mkt": {D5: b}, "d093": {}})

        orig_cls = M._classify_overwrite

        def classify(old_bars, new_bars, at, errors=None):
            t = CALLER[threading.get_ident()]
            with lock:
                n_cls[t] += 1
                k = n_cls[t]
            if t == "B" and k == 10:
                release.set()
                other_done.wait(20)
            return orig_cls(old_bars, new_bars, at, errors=errors)

        old_fetch, old_pool = M.fetch_remote_pair, M.ThreadPoolExecutor
        M.fetch_remote_pair = fetch
        M._classify_overwrite = classify
        M.ThreadPoolExecutor = Pool2
        try:
            errs = []
            barrier = threading.Barrier(2)

            def worker(batch):
                CALLER[threading.get_ident()] = batch
                barrier.wait()
                try:
                    M.assess_ready_source("d093", D5, CFG)
                except Exception as e:  # pragma: no cover
                    errs.append((batch, repr(e)))
            ths = [threading.Thread(target=worker, args=(k,)) for k in ("A", "B")]
            for t in ths:
                t.start()
            for t in ths:
                t.join()
        finally:
            M.fetch_remote_pair = old_fetch
            M._classify_overwrite = orig_cls
            M.ThreadPoolExecutor = old_pool
        assert not errs, errs
        j = _journal(td)
        rows = [e for e in j if e.get("kind") != "fill" and e.get("symbol") != "sh000300"]
        b_rows = [e for e in rows if e.get("close") == CLOSE["B"]]
        a_rows = [e for e in rows if e.get("close") == CLOSE["A"]]
        assert len(b_rows) == NSYM and len(a_rows) == NSYM, (len(b_rows), len(a_rows), rows[:3])
        fp = [e for e in b_rows if "batch_errors" in e]
        fn = [e for e in a_rows if "batch_errors" not in e]
        assert not fp, ("正常批 B 的行被标上别批的 batch_errors（读到了进程级 _LAST_FETCH）", fp[:2])
        assert not fn, ("超时批 A 的行丢了自己的 batch_errors", fn[:2])
        assert all(e["batch_errors"] == SIG["A"] for e in a_rows), a_rows[:2]
        # 行上的 at 必须属于各自批次：A 的行 at 晚于 B 的前 10 行（A 在放行后才写）
        return {"b_rows": len(b_rows), "a_rows": len(a_rows), "false_positive": len(fp), "false_negative": len(fn)}


def test_w6_assess_batch_errors_reachable_paths():
    """a1de mail#6267 C：W4 钉的是不可达路径——assess('mkt') include_d093=False，errors 只可能含 mkt，而 mkt 空 ⟹
    fetched 空 ⟹ 0 事件，所以 mkt 快路自身永远产不出 batch_errors；真实可达的是回退 assess('d093')（W4 没用例）。
    用真实 fetch_remote_pair（只 patch _http_json）把两侧都钉成断言：
      A assess('d093') + d093 超时：source_change（d093/10 本地 → mkt/12 覆盖？不——d093 超时则 merged 只有 mkt）带 batch_errors.d093；
      B assess('mkt') + mkt 超时：0 行（不可达写成断言；若将来有人让 mkt 路径也产行，这条会提醒补白名单）。"""
    def _run(source, fail):
        with tempfile.TemporaryDirectory(prefix="bars-lock-w6-") as td:
            _fresh(td)
            C.BASE = td
            os.makedirs(os.path.join(td, "cache", "minute", D), exist_ok=True)
            M.all_universe_symbols = lambda asof, cfg=None: ["sh600001"]
            M.sina_daily_from_minutes = lambda sym, day: None
            M.save_local_bars("sh600001", {D: daily(D, 10.0, src="d093")})
            M.save_local_bars("sh000300", {})
            cfg = dict(CFG, data=dict(CFG["data"], d093_url="http://127.0.0.1:1/api/v1/kline",
                                      mkt_url="http://127.0.0.1:1/kline/daily"))

            def http(url, timeout=20):
                if "kline/daily" in url:
                    if fail == "mkt":
                        raise TimeoutError("timed out")
                    return {"rows": [{"ts": D, "open": 12.0, "high": 12.0, "low": 12.0, "close": 12.0,
                                      "volume": 1000, "amount": 12000.0}]}
                if fail == "d093":
                    raise TimeoutError("timed out")
                return {"data": [{"ts": D, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 1000}]}
            old = M._http_json
            M._http_json = http
            try:
                M.assess_ready_source(source, D, cfg)
            finally:
                M._http_json = old
            j = _journal(td)
            h = json.load(open(os.path.join(td, "state", "sources_health.json"), encoding="utf-8"))
            b = M.load_local_bars("sh600001", use_mem=False).get(D) or {}
            return ([{"kind": e["kind"], "from": e.get("from_src"), "to": e.get("to_src"),
                      "be": e.get("batch_errors")} for e in j if e.get("symbol") == "sh600001"],
                    (b.get("src"), b.get("close")),
                    ("batch_errors" in ((h.get("cache_guard") or {}).get("last_same_value_source_change") or {}).get("example", {})))
    ja, va, ga = _run("d093", "d093")
    # d093 超时：merged 只有 mkt/12 → 本地 d093/10 被覆盖 → source_change 带 batch_errors.d093（可达路径）
    assert ja == [{"kind": "source_change", "from": "d093", "to": "mkt", "be": {"d093": "TimeoutError: timed out"}}], ja
    assert va == ("mkt", 12.0), va
    jb, vb, gb = _run("mkt", "mkt")
    # mkt 超时：fetched 空 → 0 事件、磁盘不动（不可达写成断言）
    assert jb == [] and vb == ("d093", 10.0), (jb, vb)
    assert ga is False and gb is False, (ga, gb)
    return {"d093_timeout": ja, "mkt_timeout_rows": jb, "mkt_disk": vb}


def test_w7_assess_source_upgrade_carries_and_same_value_example_does_not():
    """a1de mail#6267 C：W4 没钉 assess 路径的 source_upgrade 与 same_value 两侧。
      · 本地 sina/10 → 官方 mkt/12 → source_upgrade 带 batch_errors（M4n「白名单去 source_upgrade」会丢）；
      · 本地 d093/10 → mkt/10 同值 → same_value 不进 journal、cache_guard.last_same_value_source_change.example 不带 batch_errors
        （M4i/M4u「白名单加 same_value」会把标注漏进 example / flog.cache_changes）。"""
    with tempfile.TemporaryDirectory(prefix="bars-lock-w7-") as td:
        _fresh(td)
        C.BASE = td
        os.makedirs(os.path.join(td, "cache", "minute", D), exist_ok=True)
        syms = ["sh600001", "sh600002"]
        M.all_universe_symbols = lambda asof, cfg=None: syms
        M.sina_daily_from_minutes = lambda sym, day: None
        M.save_local_bars("sh600001", {D: daily(D, 10.0, src="sina")})
        M.save_local_bars("sh600002", {D: daily(D, 10.0, src="d093")})
        M.save_local_bars("sh000300", {})
        closes = {"sh600001": 12.0, "sh600002": 10.0, "sh000300": 11.0}

        def fetch(sym, start, end, cfg=None, timeout=0, include_d093=True):
            b = daily(D, closes[sym], src="mkt")
            return ({D: b}, {"selected": "mkt", "errors": {"mkt": "TimeoutError: partial"}}, {"mkt": {D: b}, "d093": {}})
        old = M.fetch_remote_pair
        M.fetch_remote_pair = fetch
        try:
            M.assess_ready_source("d093", D, CFG)
        finally:
            M.fetch_remote_pair = old
        j = _journal(td)
        by = {e["symbol"]: e for e in j}
        assert by["sh600001"]["kind"] == "source_upgrade" and by["sh600001"].get("batch_errors") == {"mkt": "TimeoutError: partial"}, by["sh600001"]
        assert "sh600002" not in by, by                                               # same_value 不进 journal
        assert by["sh000300"]["kind"] == "fill" and "batch_errors" not in by["sh000300"], by["sh000300"]
        h = json.load(open(os.path.join(td, "state", "sources_health.json"), encoding="utf-8"))
        g = h["cache_guard"]
        ex = (g.get("last_same_value_source_change") or {}).get("example") or {}
        assert ex.get("symbol") == "sh600002" and "batch_errors" not in ex, ex
        assert g["same_value_source_changes_total"] == 1, g
        return {"source_upgrade": by["sh600001"], "same_value_example": ex}


if __name__ == "__main__":
    res = {}
    for name, fn in (("a_value_change", test_a_value_change_is_journalled),
                     ("b_same_value_refresh", test_b_same_value_is_refresh),
                     ("c_control_lost_update", test_c_control_lost_update_without_lock),
                     ("d_two_processes", test_d_two_processes_no_lost_update),
                     ("e_two_threads", test_e_two_threads_no_lost_update),
                     ("f_reread_inside_lock", test_f_update_one_symbol_rereads_inside_lock),
                     ("g_degrade", test_g_lock_degrades_without_raising),
                     ("h_reentrant", test_h_reentrant_same_thread),
                     ("i_per_symbol_locks", test_i_per_symbol_locks_do_not_serialize),
                     ("j_journal_order", test_j_journal_order_matches_disk),
                     ("k_assess_journalled", test_k_assess_overwrite_is_journalled),
                     ("l_journal_once", test_l_update_one_symbol_journals_once),
                     ("m_no_full_refetch", test_m_history_from_first_trading_day_no_full_refetch),
                     ("n_missing_early_still_full", test_n_missing_early_history_still_full_refetch),
                     ("o_no_calendar_old_behaviour", test_o_no_index_calendar_keeps_old_behaviour),
                     ("p_allow_net_false_no_lock_files", test_p_allow_net_false_leaves_no_lock_files),
                     ("q_same_value_abs_floor", test_q_same_value_tolerance_abs_floor),
                     ("r_floor_cache_key_has_base", test_r_floor_cache_key_includes_base),
                     ("s_floor_not_before_need_start", test_s_floor_not_before_need_start),
                     ("t_floor_failure_not_cached", test_t_floor_read_failure_not_cached),
                     ("v_narrow_then_normal_visible", test_v_narrow_window_then_normal_window_is_visible),
                     ("w_d093_empty_multi_day_flip", test_w_d093_empty_batch_multi_day_flip_then_restore),
                     ("w2_batch_errors_kinds", test_w2_batch_errors_kinds_source_upgrade_and_value_change),
                     ("w3_fill_no_batch_errors", test_w3_fill_rows_never_carry_batch_errors),
                     ("w4_assess_batch_errors", test_w4_assess_path_carries_batch_errors),
                     ("w5_assess_errors_from_this_batch", test_w5_assess_batch_errors_come_from_this_batch_not_process_global),
                     ("w6_assess_reachable_paths", test_w6_assess_batch_errors_reachable_paths),
                     ("w7_assess_upgrade_and_same_value", test_w7_assess_source_upgrade_carries_and_same_value_example_does_not)):
        res[name] = fn()
    print(json.dumps({"ok": True, "case": "bars_write_lock", "result": res}, ensure_ascii=False))
