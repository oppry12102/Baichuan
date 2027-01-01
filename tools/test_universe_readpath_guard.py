#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""a1de mail#3920 F2/F4-R3/F6 回归：/universe 读路径两条旁路 + 排序键 None + 无变更不重写 fetch_log。

  A. F2-R4a 命中未过期缓存也要重验：修复前形状（行内无 TRADE_DATE）当未命中 → 重取并走守卫
     （守卫拒绝 → ok=False，不落盘）；新形状（行内 TRADE_DATE == data.date）→ 命中不重取。
  B. F2-R4b 守卫拒绝/取数失败 → 不回 stale 旧表（ok=False），调用方据 ok/stale 拒绝，
     不再「静默用上一份表」；成功重取仍写盘。
  C. F4-R3 _universe_key_rows 遇 CLOSE_PRICE/TOTAL_MARKET_CAP 为 None 或同 SECUCODE 不抛 TypeError。
  F. F6 ensure_bars（allow_net=False、无变更）不再重写 state/bars_fetch_log.json（mtime 不变）。
全部打桩/临时目录，不联网、不写生产。
"""
import json
import os
import sys
import tempfile
import time
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "src"))
sys.path.insert(0, str(BASE / "data_plane"))

import importlib.util  # noqa: E402

spec = importlib.util.spec_from_file_location("arena_data_rp", BASE / "data_plane" / "arena_data.py")
A = importlib.util.module_from_spec(spec)
spec.loader.exec_module(A)

import common as C  # noqa: E402
import market as M  # noqa: E402


def _rows(date, n=120, bump=0.0):
    return [{"SECURITY_CODE": "%06d" % (600000 + i), "SECUCODE": "%06d.SH" % (600000 + i),
             "SECURITY_NAME_ABBR": "x", "TOTAL_MARKET_CAP": 1.0e10 - i * 1e6,
             "CLOSE_PRICE": round(10.0 + i * 0.01 + bump, 4),
             "TRADE_DATE": date + " 00:00:00"} for i in range(n)]


def _old_shape(date, n=120):
    """修复前写的缓存形状：行内没有 TRADE_DATE。"""
    out = []
    for i in range(n):
        r = _rows(date, n)[i]
        r.pop("TRADE_DATE")
        out.append(r)
    return out


def case_a_readpath_revalidates():
    td = tempfile.mkdtemp(prefix="uni-r4a-")
    old_cache = A.CACHE
    out = {}
    try:
        A.CACHE = td
        # 修复前形状 + 未过期（_ts 刚写）→ 必须当未命中重取（守卫会跑）
        p = os.path.join(td, "universe-all-2026-12-31_t300.json")
        json.dump({"ok": True, "as_of": "2026-12-01T00:00:00Z", "_ts": time.time(),
                   "data": {"date": "2026-12-31", "count": 120, "rows": _old_shape("2026-12-31")}},
                  open(p, "w"))
        called = {"n": 0}
        old_get = A._get

        def fake_get(url, timeout=15, data=None, headers=None):
            called["n"] += 1
            return {"result": {"data": _rows("2026-12-31", 120, bump=0.05)}}

        A._get = fake_get
        try:
            d = A._universe_cached("2026-12-31", 300)
            assert called["n"] >= 1, "旧形状缓存竟被直接采信（未重验）"
            assert d.get("ok") is True and "TRADE_DATE" in d["data"]["rows"][0], d.get("ok")
            # 写回的缓存带 TRADE_DATE；再来一次应命中不重取
            called["n"] = 0
            d2 = A._universe_cached("2026-12-31", 300)
            assert called["n"] == 0 and d2["data"]["date"] == "2026-12-31"
            out["old_shape_refetched"] = True
            out["new_shape_hits_cache"] = True
        finally:
            A._get = old_get
    finally:
        A.CACHE = old_cache
        import shutil
        shutil.rmtree(td, ignore_errors=True)
    return out


def case_b_no_stale_on_guard_reject():
    td = tempfile.mkdtemp(prefix="uni-r4b-")
    old_cache = A.CACHE
    out = {}
    try:
        A.CACHE = td
        # 旧式缓存（过期 + 无 TRADE_DATE），且取数会被守卫拒 → 不得回 stale 旧表
        p = os.path.join(td, "universe-all-2027-01-04_t300.json")
        json.dump({"ok": True, "as_of": "2026-12-01T00:00:00Z", "_ts": time.time() - 7200,
                   "data": {"date": "2027-01-04", "count": 120, "rows": _old_shape("2027-01-04")}},
                  open(p, "w"))
        old_get = A._get

        def guard_reject(*a, **k):
            raise RuntimeError("universe table identical to previous snapshot 2026-12-31 "
                               "(silent carry-forward suspected)")

        A._get = guard_reject
        try:
            d = A._universe_cached("2027-01-04", 300)
            assert d.get("ok") is False and "identical" in str(d.get("error")), d
            assert not d.get("stale"), d
            out["guard_reject_no_stale"] = True
            # 对照：通用 _cached 默认仍回 stale（其它 key 的老语义不变）
            d2 = A._cached("universe", "all", "2027-01-04_t300", fetch=guard_reject)
            assert d2.get("stale") is True and d2.get("ok") is True, d2.get("stale")
            out["generic_cached_stale_kept"] = True
        finally:
            A._get = old_get
    finally:
        A.CACHE = old_cache
        import shutil
        shutil.rmtree(td, ignore_errors=True)
    return out


def case_c_keyrows_none_safe():
    rows = [{"SECUCODE": "600000.SH", "CLOSE_PRICE": None, "TOTAL_MARKET_CAP": None},
            {"SECUCODE": "600000.SH", "CLOSE_PRICE": 10.0, "TOTAL_MARKET_CAP": 1e10},
            {"SECUCODE": "", "CLOSE_PRICE": "bad", "TOTAL_MARKET_CAP": 1e9}]
    k = A._universe_key_rows(rows)
    assert len(k) == 3 and all(isinstance(x[1], float) and isinstance(x[2], float) for x in k), k
    assert A._universe_key_rows([None, "x", 3]) == []      # 非 dict 行被忽略，不抛
    return {"none_safe_rows": len(k)}


def case_f_no_fetchlog_rewrite():
    td = tempfile.mkdtemp(prefix="uni-f6-")
    old_base = C.BASE
    out = {}
    try:
        os.makedirs(os.path.join(td, "state"), exist_ok=True)
        os.makedirs(os.path.join(td, "cache", "bars"), exist_ok=True)
        logp = os.path.join(td, "state", "bars_fetch_log.json")
        json.dump({"sh600000": {"end": "2026-12-31", "ts": 1.0}}, open(logp, "w"))
        mt0 = os.stat(logp).st_mtime_ns
        time.sleep(0.02)
        C.BASE = td
        cfg = C.load_config()
        M.ensure_bars(["sh600000"], "2026-01-01", "2026-12-31", cfg=cfg, allow_net=False)
        mt1 = os.stat(logp).st_mtime_ns
        assert mt0 == mt1, "无变更的 ensure_bars 仍重写了 bars_fetch_log.json"
        out["unchanged_log_not_rewritten"] = True
    finally:
        C.BASE = old_base
        M._BARS_MEM.clear(); M._BARS_STAT.clear()
        M._FETCHED_TAIL.clear()
        import shutil
        shutil.rmtree(td, ignore_errors=True)
    return out


def case_g_fetchlog_still_saved_on_change():
    """F6 反向：本批真的有变更（flog[sym] 变了）→ 仍要落盘。"""
    td = tempfile.mkdtemp(prefix="uni-f6b-")
    old_base, old_upd = C.BASE, M._update_one_symbol
    out = {}
    try:
        os.makedirs(os.path.join(td, "state"), exist_ok=True)
        C.BASE = td
        cfg = C.load_config()

        def fake_upd(sym, need_start, end, cfg, force=False, allow_net=True, fetch_log=None,
                     changes_sink=None, allow_sina_fill=True):
            fetch_log[sym] = {"end": end, "ts": 123.0, "src": "mkt"}
            return sym, {}

        M._update_one_symbol = fake_upd
        M.ensure_bars(["sh600000"], "2026-01-01", "2026-12-31", cfg=cfg, allow_net=False)
        got = json.load(open(os.path.join(td, "state", "bars_fetch_log.json")))
        assert got.get("sh600000", {}).get("end") == "2026-12-31", got
        out["changed_log_saved"] = True
    finally:
        C.BASE = old_base
        M._update_one_symbol = old_upd
        import shutil
        shutil.rmtree(td, ignore_errors=True)
    return out


def main():
    res = {"a_readpath_revalidates": case_a_readpath_revalidates(),
           "b_no_stale_on_guard_reject": case_b_no_stale_on_guard_reject(),
           "c_keyrows_none_safe": case_c_keyrows_none_safe(),
           "f_no_fetchlog_rewrite": case_f_no_fetchlog_rewrite(),
           "g_fetchlog_still_saved_on_change": case_g_fetchlog_still_saved_on_change()}
    print(json.dumps({"ok": True, "case": "universe_readpath_guard", "network_access": False,
                      "result": res}, ensure_ascii=False))


if __name__ == "__main__":
    main()
