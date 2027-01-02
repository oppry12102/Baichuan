#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""晚上市标的只走尾部增量：flog.first_day 语义（听澜 e62e mail#5453 follow-up）。

背景：49fc4cd 把「history_start=2017-01-01 是周日 → min(local) > need_start 恒真 → 200/200 整表重抓」
修成与 `_history_floor`（首个交易日 2017-01-03）比；e62e 复核指出残余：晚上市标的
（min(local)=上市日 > floor）仍有 70/200 只每晚整表重抓（占行数 23%）。最小改法：整表抓取后若
两源并集的最早日期 == 本地最早日 → 确认「该日本身就是上市首日」，写 flog.first_day；之后
下界取 max(floor, first_day)，只走 12 天尾部增量。

覆盖（全部 tmpdir，零生产读写、无网络）：
  A 夹具：IPOs 晚于 floor，flog 无 first_day → 仍整表重抓（need_start），抓后写 first_day；
  B 同一夹具再跑一次（flog 带 first_day）→ req_start = 尾部窗口（max(12 天前, need_start)），
    且 first_day 保留不变（重复抓不丢）；
  C 可疑失败（TimeoutError）→ 不确认、不写 first_day（远端可能还有更早数据）；
  D d093 404 不算可疑（次新股该源本就没有）→ 确认写 first_day（生产 sh688801 形态）；
  E 远端最早日 < 本地最早日（本地缺早期段）→ 本轮不确认（信任窗口=本地最早==两源最早）；合并后本地早期段被补上，下一次整表才确认；
  F 本地最早日 == floor（正常 2016 年前上市/老票）→ 不写 first_day（不需要）；
  G 远端本轮没给到本地最早日（rmin > local_min，缺段）→ 不确认；
  H 有 first_day 后本地被截断（min(local) > first_day）→ 仍整表重抓修复（回归面守住）；
  I 首日确认后，尾部增量抓取不再重写 first_day（old_fd 保留，不是 None）；
  J 尾部刷新不写 journal / 不建 health（first_day 是纯取数记录语义）。
  K 端到端 ensure_bars：首次整表确认 first_day 落盘；第二次只走尾部窗口，first_day 保留。
  X（a1de mail#5901 ④）任一官方源**静默空**（有响应 0 行、无 error）→ 不确认（d093 是历史优先源，缺席时 rmin 只是 mkt 的最早日）；
    对照：该源 404 仍算合法缺席（D）；两源都在且同值 → 正常确认（A）。
  L/W（a1de mail#5752 B）first_day 是 window-bound：flog 同时记 first_day_floor（确认时 floor）；
    floor 前移（指数缓存补到更早 / history_start 前移）→ first_day 失效 → 整表重抓并按新 floor 重确认；
    floor 相同 → 仍只走尾部；尾部刷新保留 first_day_floor 不漂移；缺 first_day_floor 的旧条目视为未确认。
"""
import json
import os
import sys
import tempfile
from pathlib import Path

BASE = str(Path(__file__).resolve().parents[1])
sys.path.insert(0, BASE + "/src")
import common as C  # noqa: E402
import market as M  # noqa: E402

SYM = "sh600001"
CFG = {"universe": {"index_symbol": "sh000300", "extra_universe_symbols": []},
       "data": {"history_start": "2099-01-01", "fetch_workers": 2,
                "fetch_timeout_s": 0.01, "parallel_history_refresh": True,
                "readiness": {"coverage_min": 0.98, "sina_reference_min": 0.0,
                              "price_rel_tolerance": 0.005, "price_abs_floor": 0.02,
                              "volume_rel_tolerance": 0.10, "divergence_ratio_max": 0.02,
                              "retry_seconds": 300}},
       "schedule": {"eod_ready_hms": "15:30:00"}}

import datetime as _dt


def _days(start, n):
    d0 = _dt.date.fromisoformat(start)
    out = []
    i = 0
    while len(out) < n:
        d = d0 + _dt.timedelta(days=i)
        if d.weekday() < 5:
            out.append(d.isoformat())
        i += 1
    return out


def daily(day, close=10.0, volume=1000.0, src="d093"):
    return {"ts": day, "open": close, "high": close, "low": close, "close": close,
            "volume": volume, "prev_close": close, "amount": close * volume,
            "src": src, "sources": {"price": src, "volume": src}}


def _fresh(td):
    os.makedirs(os.path.join(td, "cache", "bars"), exist_ok=True)
    os.makedirs(os.path.join(td, "state"), exist_ok=True)
    M._BARS_MEM.clear(); M._BARS_STAT.clear(); M._LAST_FETCH.clear(); M._FETCHED_TAIL.clear()
    M._HISTORY_FLOOR_CACHE.clear()
    C.BASE = td


# 夹具：指数 2099-01-02 起 40 个交易日；SYM 2099-01-23（第 16 个交易日）才上市（模拟 IPO 晚于 floor）
IDX_DAYS = _days("2099-01-02", 50)
IPO = IDX_DAYS[15]                       # 晚上市首日
LOCAL_DAYS = IDX_DAYS[15:40]             # 本地从上市首日起，到第 40 个交易日（END 之后还有 10 天）
END = IDX_DAYS[-1]                       # 远端目标日 > max(local) → 有尾部增量要抓


def _setup_late(td, first_day=None, first_day_floor=None):
    _fresh(td)
    M.save_local_bars("sh000300", {d: daily(d) for d in IDX_DAYS})
    M.save_local_bars(SYM, {d: daily(d) for d in LOCAL_DAYS})
    flog = {}
    if first_day:
        flog[SYM] = {"end": "2099-01-01", "ts": 0.0, "src": "d093", "errors": {},
                     "cache_sources": {}, "first_day": first_day,
                     "first_day_floor": first_day_floor if first_day_floor is not None else IDX_DAYS[0]}
    return flog


def _run(fetch_fn, flog, end=END, force=True):
    old = M.fetch_remote_pair
    M.fetch_remote_pair = fetch_fn
    try:
        return M._update_one_symbol(SYM, "2099-01-01", end, CFG, force=force, fetch_log=flog)
    finally:
        M.fetch_remote_pair = old


def test_a_full_refetch_confirms_and_writes_first_day():
    with tempfile.TemporaryDirectory(prefix="fd-a-") as td:
        flog = _setup_late(td)
        seen = []

        def fetch(sym, start, end, cfg=None, timeout=20, include_d093=True):
            seen.append(start)
            bars = {d: daily(d) for d in LOCAL_DAYS}
            return bars, {"selected": "d093", "errors": {}}, {"mkt": {d: daily(d, src="mkt") for d in bars}, "d093": bars}

        _run(fetch, flog)
        assert seen and seen[0] == "2099-01-01", seen          # 无 first_day → 整表
        assert flog[SYM]["first_day"] == IPO, flog[SYM]
        assert flog[SYM]["first_day_floor"] == IDX_DAYS[0], flog[SYM]        # 确认时的 floor 一并落盘
        return {"req_start": seen[0], "first_day": flog[SYM]["first_day"], "floor": flog[SYM]["first_day_floor"]}


def test_b_with_first_day_tail_only_and_kept():
    with tempfile.TemporaryDirectory(prefix="fd-b-") as td:
        flog = _setup_late(td, first_day=IPO)
        seen = []

        def fetch(sym, start, end, cfg=None, timeout=20, include_d093=True):
            seen.append(start)
            bars = {d: daily(d) for d in LOCAL_DAYS}
            return bars, {"selected": "d093", "errors": {}}, {"mkt": {d: daily(d, src="mkt") for d in bars}, "d093": bars}

        _run(fetch, flog)
        assert seen, "should fetch tail"
        assert seen[0] > "2099-01-20", seen                     # 尾部窗口（12 天），不是 need_start
        assert flog[SYM]["first_day"] == IPO, flog[SYM]         # 保留
        assert flog[SYM]["first_day_floor"] == IDX_DAYS[0], flog[SYM]   # floor 不漂移
        return {"req_start": seen[0], "first_day": flog[SYM]["first_day"], "floor": flog[SYM]["first_day_floor"]}


def test_b2_tail_without_first_day_still_full():
    """对照：没有 first_day 时仍是整表（证明 B 的尾部窗口来自 first_day 语义）。"""
    with tempfile.TemporaryDirectory(prefix="fd-b2-") as td:
        flog = _setup_late(td)
        seen = []
        def fetch(sym, start, end, cfg=None, timeout=20, include_d093=True):
            seen.append(start)
            return ({}, {"selected": "none", "errors": {}}, {"mkt": {}, "d093": {}})
        _run(fetch, flog)
        assert seen[0] == "2099-01-01", seen
        return {"req_start": seen[0]}


def test_c_suspicious_error_no_first_day():
    with tempfile.TemporaryDirectory(prefix="fd-c-") as td:
        flog = _setup_late(td)
        def fetch(sym, start, end, cfg=None, timeout=20, include_d093=True):
            bars = {d: daily(d) for d in LOCAL_DAYS}
            return bars, {"selected": "d093", "errors": {"mkt": "TimeoutError: timed out"}}, \
                   {"mkt": {d: daily(d, src="mkt") for d in bars}, "d093": bars}
        _run(fetch, flog)
        assert "first_day" not in flog[SYM], flog[SYM]
        return {"first_day": flog[SYM].get("first_day")}


def test_d_404_not_suspicious_writes_first_day():
    with tempfile.TemporaryDirectory(prefix="fd-d-") as td:
        flog = _setup_late(td)
        def fetch(sym, start, end, cfg=None, timeout=20, include_d093=True):
            bars = {d: daily(d, src="mkt") for d in LOCAL_DAYS}
            return bars, {"selected": "mkt", "errors": {"d093": "HTTPError: HTTP Error 404: Not Found"}}, \
                   {"mkt": bars, "d093": {}}
        _run(fetch, flog)
        assert flog[SYM]["first_day"] == IPO, flog[SYM]
        return {"first_day": flog[SYM]["first_day"], "errors": flog[SYM]["errors"]}


def test_e_remote_earlier_not_confirmed():
    with tempfile.TemporaryDirectory(prefix="fd-e-") as td:
        flog = _setup_late(td)
        # 远端有更早数据（LOCAL 缺 IPO 后的 2 天）→ 不确认，且合并后本地被补上
        bars = {d: daily(d) for d in LOCAL_DAYS[2:]}
        def fetch(sym, start, end, cfg=None, timeout=20, include_d093=True):
            return bars, {"selected": "d093", "errors": {}}, {"mkt": {d: daily(d, src="mkt") for d in bars}, "d093": bars}
        _run(fetch, flog)
        assert "first_day" not in flog[SYM], flog[SYM]
        loc = M.load_local_bars(SYM, use_mem=False)
        assert min(loc) == IPO, min(loc)                        # 缺的早期两天被补进来了
        return {"first_day": flog[SYM].get("first_day"), "local_min": min(loc)}


def test_f_old_symbol_at_floor_no_first_day():
    with tempfile.TemporaryDirectory(prefix="fd-f-") as td:
        _fresh(td)
        M.save_local_bars("sh000300", {d: daily(d) for d in IDX_DAYS})
        M.save_local_bars(SYM, {d: daily(d) for d in IDX_DAYS})      # 从 floor 起（老票）
        flog = {}
        def fetch(sym, start, end, cfg=None, timeout=20, include_d093=True):
            bars = {d: daily(d) for d in IDX_DAYS}
            return bars, {"selected": "d093", "errors": {}}, {"mkt": {d: daily(d, src="mkt") for d in bars}, "d093": bars}
        _run(fetch, flog)
        assert "first_day" not in (flog.get(SYM) or {}), flog.get(SYM)
        return {"flog_keys": sorted((flog.get(SYM) or {}).keys())[:4]}


def test_g_truncated_remote_not_confirmed():
    with tempfile.TemporaryDirectory(prefix="fd-g-") as td:
        flog = _setup_late(td)
        bars = {d: daily(d) for d in LOCAL_DAYS[2:]}             # 远端没给本地最早的 2 天
        def fetch(sym, start, end, cfg=None, timeout=20, include_d093=True):
            return bars, {"selected": "d093", "errors": {}}, {"mkt": {d: daily(d, src="mkt") for d in bars}, "d093": bars}
        _run(fetch, flog)
        assert "first_day" not in flog[SYM], flog[SYM]
        return {"first_day": flog[SYM].get("first_day")}


def test_h_truncated_local_still_full_refetch():
    """有 first_day 后本地被截断（min(local) > first_day）→ 仍整表修复。"""
    with tempfile.TemporaryDirectory(prefix="fd-h-") as td:
        flog = _setup_late(td, first_day=IPO)
        M.save_local_bars(SYM, {d: daily(d) for d in LOCAL_DAYS[3:]})   # 缺头 3 天
        seen = []
        def fetch(sym, start, end, cfg=None, timeout=20, include_d093=True):
            seen.append(start)
            bars = {d: daily(d) for d in LOCAL_DAYS}
            return bars, {"selected": "d093", "errors": {}}, {"mkt": {d: daily(d, src="mkt") for d in bars}, "d093": bars}
        _run(fetch, flog)
        assert seen[0] == "2099-01-01", seen
        assert min(M.load_local_bars(SYM, use_mem=False)) == IPO
        assert flog[SYM]["first_day"] == IPO
        return {"req_start": seen[0], "first_day": flog[SYM]["first_day"]}


def test_i_tail_keeps_first_day_and_no_journal():
    with tempfile.TemporaryDirectory(prefix="fd-i-") as td:
        flog = _setup_late(td, first_day=IPO)
        def fetch(sym, start, end, cfg=None, timeout=20, include_d093=True):
            bars = {d: daily(d) for d in LOCAL_DAYS}
            return bars, {"selected": "d093", "errors": {}}, {"mkt": {d: daily(d, src="mkt") for d in bars}, "d093": bars}
        _run(fetch, flog)
        assert flog[SYM]["first_day"] == IPO
        jp = os.path.join(td, "state", "bar_source_events.jsonl")
        rows = [json.loads(x) for x in open(jp, encoding="utf-8")] if os.path.exists(jp) else []
        assert rows == [], rows                                   # 同值刷新不写 journal
        assert not os.path.exists(os.path.join(td, "state", "sources_health.json"))
        return {"journal_rows": len(rows)}


def test_k_end_to_end_persisted_and_tail():
    """端到端：ensure_bars 首次整表确认 first_day 并落盘；第二次只走尾部窗口，first_day 保留。"""
    with tempfile.TemporaryDirectory(prefix="fd-k-") as td:
        _fresh(td)
        M.save_local_bars("sh000300", {d: daily(d) for d in IDX_DAYS})
        M.save_local_bars(SYM, {d: daily(d) for d in LOCAL_DAYS})
        M._save_fetch_log({})
        seen = []

        def fetch(sym, start, end, cfg=None, timeout=20, include_d093=True):
            seen.append(start)
            bars = {d: daily(d) for d in LOCAL_DAYS}
            return bars, {"selected": "d093", "errors": {}}, {"mkt": {d: daily(d, src="mkt") for d in bars}, "d093": bars}

        old = M.fetch_remote_pair
        M.fetch_remote_pair = fetch
        try:
            M.ensure_bars([SYM], "2099-01-01", END, cfg=CFG, force=True)
            assert seen and seen[0] == "2099-01-01", seen
            disk = json.load(open(os.path.join(td, "state", "bars_fetch_log.json"), encoding="utf-8"))
            assert disk[SYM].get("first_day") == IPO, disk[SYM].get("first_day")
            M._FETCHED_TAIL.clear()
            seen.clear()
            M.ensure_bars([SYM], "2099-01-01", END, cfg=CFG, force=True)
            assert seen and seen[0] > "2099-01-20", seen
            disk = json.load(open(os.path.join(td, "state", "bars_fetch_log.json"), encoding="utf-8"))
            assert disk[SYM].get("first_day") == IPO
        finally:
            M.fetch_remote_pair = old
        return {"first_req": "2099-01-01", "second_req": seen[0], "first_day": IPO}


def test_w_floor_moved_invalidates_first_day_then_reconfirms():
    """a1de mail#5752 B：history_start 前移 + 指数缓存补到更早 → floor 前移 → 旧 first_day（按旧 floor 确认）失效 → 整表；
    整表后远端在 [新 floor, …) 内的最早日 = 上市日 → 重确认 first_day，first_day_floor = 新 floor。"""
    with tempfile.TemporaryDirectory(prefix="fd-w-") as td:
        flog = _setup_late(td, first_day=IPO)                  # first_day_floor = IDX_DAYS[0]
        old_floor = IDX_DAYS[0]
        EARLY = _days("2098-12-01", 10)                        # 指数缓存往前补 10 个交易日，history_start 也前移到这
        M.save_local_bars("sh000300", {d: daily(d) for d in EARLY + IDX_DAYS})
        M._HISTORY_FLOOR_CACHE.clear()
        NEW_NEED = EARLY[0]
        new_floor = M._history_floor(NEW_NEED, CFG)
        assert new_floor == EARLY[0] != old_floor, (new_floor, old_floor)
        seen = []

        def fetch(sym, start, end, cfg=None, timeout=20, include_d093=True):
            seen.append(start)
            bars = {d: daily(d) for d in LOCAL_DAYS}          # 远端在 [新 floor, …) 内最早仍只到 IPO
            return bars, {"selected": "d093", "errors": {}}, {"mkt": {d: daily(d, src="mkt") for d in bars}, "d093": bars}
        old = M.fetch_remote_pair
        M.fetch_remote_pair = fetch
        try:
            M._update_one_symbol(SYM, NEW_NEED, END, CFG, force=True, fetch_log=flog)
        finally:
            M.fetch_remote_pair = old
        assert seen == [NEW_NEED], seen                       # 失效 → 整表
        assert flog[SYM]["first_day"] == IPO, flog[SYM]       # 重确认（新窗口内可达最早日不变）
        assert flog[SYM]["first_day_floor"] == new_floor, flog[SYM]
        return {"old_floor": old_floor, "new_floor": new_floor, "req_start": seen[0], "fd": flog[SYM]["first_day"]}


def test_w2_legacy_entry_without_floor_is_unconfirmed():
    """旧格式条目（只有 first_day、没有 first_day_floor）→ 视为未确认 → 整表（宁可多抓一次，不盲信过期窗口）。"""
    with tempfile.TemporaryDirectory(prefix="fd-w2-") as td:
        flog = _setup_late(td, first_day=IPO)
        del flog[SYM]["first_day_floor"]
        seen = []

        def fetch(sym, start, end, cfg=None, timeout=20, include_d093=True):
            seen.append(start)
            bars = {d: daily(d) for d in LOCAL_DAYS}
            return bars, {"selected": "d093", "errors": {}}, {"mkt": {d: daily(d, src="mkt") for d in bars}, "d093": bars}
        _run(fetch, flog)
        assert seen == ["2099-01-01"], seen
        assert flog[SYM]["first_day_floor"] == IDX_DAYS[0], flog[SYM]
        return {"req_start": seen[0], "floor": flog[SYM]["first_day_floor"]}


def test_w3_same_floor_still_tail_with_explicit_floor():
    """对照：first_day_floor == 当前 floor → first_day 有效，只走尾部。"""
    with tempfile.TemporaryDirectory(prefix="fd-w3-") as td:
        flog = _setup_late(td, first_day=IPO, first_day_floor=IDX_DAYS[0])
        seen = []

        def fetch(sym, start, end, cfg=None, timeout=20, include_d093=True):
            seen.append(start)
            bars = {d: daily(d) for d in LOCAL_DAYS}
            return bars, {"selected": "d093", "errors": {}}, {"mkt": {d: daily(d, src="mkt") for d in bars}, "d093": bars}
        _run(fetch, flog)
        assert seen and seen[0] > "2099-01-20", seen
        assert flog[SYM]["first_day"] == IPO and flog[SYM]["first_day_floor"] == IDX_DAYS[0]
        return {"req_start": seen[0]}

def test_x_silent_empty_source_not_confirmed():
    """a1de mail#5901 ④：d093 静默空（HTTP 200 n=0，无 error）→ 不得单源确认 first_day。"""
    with tempfile.TemporaryDirectory(prefix="fd-x-") as td:
        flog = _setup_late(td)
        def fetch(sym, start, end, cfg=None, timeout=20, include_d093=True):
            bars = {d: daily(d, src="mkt") for d in LOCAL_DAYS}
            return bars, {"selected": "mkt", "errors": {}}, {"mkt": bars, "d093": {}}
        _run(fetch, flog)
        assert "first_day" not in flog[SYM], flog[SYM]
        return {"first_day": flog[SYM].get("first_day"), "errors": flog[SYM].get("errors")}


def test_x2_mkt_silent_empty_not_confirmed():
    """对称：mkt 静默空 → 同样不确认。"""
    with tempfile.TemporaryDirectory(prefix="fd-x2-") as td:
        flog = _setup_late(td)
        def fetch(sym, start, end, cfg=None, timeout=20, include_d093=True):
            bars = {d: daily(d) for d in LOCAL_DAYS}
            return bars, {"selected": "d093", "errors": {}}, {"mkt": {}, "d093": bars}
        _run(fetch, flog)
        assert "first_day" not in flog[SYM], flog[SYM]
        return {"first_day": flog[SYM].get("first_day")}


if __name__ == "__main__":
    res = {}
    for name, fn in (("a_full_confirms", test_a_full_refetch_confirms_and_writes_first_day),
                     ("b_with_fd_tail", test_b_with_first_day_tail_only_and_kept),
                     ("b2_no_fd_full", test_b2_tail_without_first_day_still_full),
                     ("c_timeout_no_confirm", test_c_suspicious_error_no_first_day),
                     ("d_404_not_suspicious", test_d_404_not_suspicious_writes_first_day),
                     ("e_remote_earlier", test_e_remote_earlier_not_confirmed),
                     ("f_old_at_floor", test_f_old_symbol_at_floor_no_first_day),
                     ("g_truncated_remote", test_g_truncated_remote_not_confirmed),
                     ("h_truncated_local", test_h_truncated_local_still_full_refetch),
                     ("i_tail_keeps_fd", test_i_tail_keeps_first_day_and_no_journal),
                     ("k_end_to_end", test_k_end_to_end_persisted_and_tail),
                     ("w_floor_moved", test_w_floor_moved_invalidates_first_day_then_reconfirms),
                     ("w2_legacy_no_floor", test_w2_legacy_entry_without_floor_is_unconfirmed),
                     ("w3_same_floor_tail", test_w3_same_floor_still_tail_with_explicit_floor),
                     ("x_d093_silent_empty_no_confirm", test_x_silent_empty_source_not_confirmed),
                     ("x2_mkt_silent_empty_no_confirm", test_x2_mkt_silent_empty_not_confirmed)):
        res[name] = fn()
    print(json.dumps({"ok": True, "case": "first_day_followup", "result": res}, ensure_ascii=False))
