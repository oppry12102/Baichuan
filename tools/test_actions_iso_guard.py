#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公司行动缓存隔离护栏（a1de mail#3226：2099 散表/合并表污染生产）。

背景：回归 tools/test_intraday_execution.py 用合成未来日 2099-01-05 调
core.intraday_run_once，而该文件不隔离 C.BASE；旧 common.get_ca() 只在首次
import 时设 ca.CACHE_DIR 并随模块缓存粘住 → 散表 cache/actions/*-2099-*.json 与
合并表 cache/actions_consol/<sym>.json（含 2027 未来除权键）落到生产。

本测试锚三条（全部零生产写入）：
  A. get_ca() 每次调用按当前 C.BASE 重锚 CACHE_DIR（切 BASE 后绝不指回生产）；
     且 arena_actions._cache_path 落在 tempdir 内。
  B. core._day_actions_for(date=未来日) 直接返回 {}，不调 get_actions_map、
     不写 cache/actions 与 cache/actions_consol（未来日没有「当日公司行动」）。
  C. 真实交易日（<= 今天北京）仍走 get_actions_map（打桩记录被调用），行为未变。
  D. 断言式巡检：用例结束生产 cache/actions 无 *2099* 文件、consol 无 >asof 键。
"""
import glob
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
import market as M  # noqa: E402

FUTURE = "2099-01-05"
TODAY = C.today_bj()


def test_get_ca_reanchor():
    prod_ca = C.get_ca()
    td = tempfile.mkdtemp(prefix="ca-reanchor-")
    old_base = C.BASE
    try:
        C.BASE = td
        ca = C.get_ca()
        assert ca.CACHE_DIR == os.path.join(td, "cache", "actions"), ca.CACHE_DIR
        assert ca.CACHE_DIR.startswith(td), "get_ca 未随 BASE 重锚（会写生产）"
        p = ca._cache_path("sh600000", "2017-01-01", FUTURE, vstart="2015-06-01")
        assert p.startswith(td), p
        assert isinstance(os.makedirs(os.path.dirname(p), exist_ok=True), type(None))
        # a1de mail#3340：另两处锚在 src/ 的常量也必须随 BASE（快照层会写、修正表只读）
        assert ca.TENCENT_QFQ_SNAP_DIR == os.path.join(td, "cache", "tencent_qfq"), ca.TENCENT_QFQ_SNAP_DIR
        sp = ca._tq_snap_path("sh600000", "2025-01-01", "2025-12-31")
        assert sp.startswith(td) and sp.startswith(ca.TENCENT_QFQ_SNAP_DIR), sp
        assert ca.CORRECTIONS_FILE == os.path.join(td, "src", "corporate_action_corrections.json"), \
            ca.CORRECTIONS_FILE
        three = {"cache_dir": ca.CACHE_DIR, "tq_snap_dir": ca.TENCENT_QFQ_SNAP_DIR,
                 "corrections_file": ca.CORRECTIONS_FILE}
        assert all(v.startswith(td) for v in three.values()), three
        # 回到生产 BASE 后应指回生产（幂等重锚，三处一起）
        C.BASE = old_base
        back = C.get_ca()
        assert back.CACHE_DIR == os.path.join(old_base, "cache", "actions")
        assert back.TENCENT_QFQ_SNAP_DIR == os.path.join(old_base, "cache", "tencent_qfq"), \
            back.TENCENT_QFQ_SNAP_DIR
        assert back.CORRECTIONS_FILE == os.path.join(old_base, "src", "corporate_action_corrections.json")
        return {"reanchor": True, "three_paths_in_td": True}
    finally:
        C.BASE = old_base
        C.get_ca()
        shutil.rmtree(td, ignore_errors=True)


def test_tencent_snap_write_stays_in_base():
    """BASE=td 时第三条腿的快照写路径落在 td 内（打桩 fetch，不联网、不真写生产）。"""
    td = tempfile.mkdtemp(prefix="ca-tqsnap-")
    old_base = C.BASE
    was_fetch = None
    ca = C.get_ca()
    was_fetch = ca._tencent_qfq_fetch
    try:
        for sub in ("cache/actions", "cache/tencent_qfq", "src"):
            os.makedirs(os.path.join(td, sub), exist_ok=True)
        C.BASE = td
        ca = C.get_ca()
        wrote = []

        def stub_fetch(symbol, start, end):
            return {("2025-%02d-%02d" % (m, d)): 10.0 + m for m in (1, 2, 3) for d in (1, 2, 3, 4, 5, 6, 7, 8)}

        ca._tencent_qfq_fetch = stub_fetch
        orig_dump = ca.atomic_json_dump

        def spy_dump(obj, path, **kw):
            wrote.append(path)
            return orig_dump(obj, path, **kw)

        ca.atomic_json_dump = spy_dump
        try:
            rows = ca._tencent_qfq_closes("sh600000", "2025-01-01", "2025-12-31")
            assert rows and len(rows) == 24, rows
            assert wrote == [os.path.join(td, "cache", "tencent_qfq",
                                          "sh600000-2025-01-01-2025-12-31.json")], wrote
            assert all(w.startswith(td) for w in wrote)
            # 第二读命中该快照（不调 fetch）
            ca._tencent_qfq_fetch = lambda *a, **k: (_ for _ in ()).throw(AssertionError("cache miss"))
            assert len(ca._tencent_qfq_closes("sh600000", "2025-01-01", "2025-12-31")) == 24
        finally:
            ca.atomic_json_dump = orig_dump
            ca._tencent_qfq_fetch = was_fetch
        return {"wrote_in_base": True, "wrote": wrote}
    finally:
        C.BASE = old_base
        ca = C.get_ca()
        ca._tencent_qfq_fetch = was_fetch
        shutil.rmtree(td, ignore_errors=True)


def test_prod_tq_snapshots_present():
    """迁移后生产快照在 <BASE>/cache/tencent_qfq（4 个旧件 sha 与备份一致）。"""
    d = os.path.join(C.BASE, "cache", "tencent_qfq")
    files = sorted(f for f in os.listdir(d) if f.endswith(".json")) if os.path.isdir(d) else []
    assert len(files) >= 4, files
    return {"n": len(files), "files": files}


def test_future_day_actions_no_fetch():
    td = tempfile.mkdtemp(prefix="day-act-fut-")
    old = (C.BASE, dict(M._BARS_MEM), dict(M._BARS_STAT))
    calls = []
    orig = M.get_actions_map
    K._DAY_ACT_CACHE.pop(FUTURE, None)

    def stub(*a, **k):
        calls.append({"end": a[2] if len(a) > 2 else k.get("end")})
        return {}

    try:
        C.BASE = td
        for sub in ("cache/actions", "cache/actions_consol", "cache/bars", "state"):
            os.makedirs(f"{td}/{sub}", exist_ok=True)
        M._BARS_MEM.clear(); M._BARS_STAT.clear()
        M.get_actions_map = stub
        acts = K._day_actions_for(["sh600000", "sz000001"], FUTURE, C.load_config())
        assert acts == {}, acts
        assert calls == [], f"未来日不得触发 get_actions_map: {calls}"
        assert glob.glob(f"{td}/cache/actions/*2099*") == []
        assert glob.glob(f"{td}/cache/actions_consol/*") == []
        # 缓存命中：第二次调用也空、也不再抓
        assert K._day_actions_for(["sh600000"], FUTURE, C.load_config()) == {}
        assert calls == []
        return {"future_day_skipped": True}
    finally:
        M.get_actions_map = orig
        C.BASE, _m, _s = old
        M._BARS_MEM.clear(); M._BARS_MEM.update(_m)
        M._BARS_STAT.clear(); M._BARS_STAT.update(_s)
        K._DAY_ACT_CACHE.pop(FUTURE, None)
        shutil.rmtree(td, ignore_errors=True)


def test_real_day_still_fetches():
    td = tempfile.mkdtemp(prefix="day-act-real-")
    old = (C.BASE, dict(M._BARS_MEM), dict(M._BARS_STAT))
    calls = []
    orig = M.get_actions_map
    K._DAY_ACT_CACHE.pop(TODAY, None)

    def stub(symbols, start, end, raw_map, cfg=None, allow_net=True, refresh_daily=True):
        calls.append({"start": start, "end": end, "n": len(symbols)})
        return {"sh600000": {"2026-12-31": {"date": "2026-12-31", "cash_div": 0.1,
                                            "share_mult": 1.0, "validated": True}}}

    try:
        C.BASE = td
        for sub in ("cache/actions", "cache/actions_consol", "cache/bars", "state"):
            os.makedirs(f"{td}/{sub}", exist_ok=True)
        M._BARS_MEM.clear(); M._BARS_STAT.clear()
        M.get_actions_map = stub
        # 历史日（<= 今天）仍走 get_actions_map（行为未变）
        acts = K._day_actions_for(["sh600000"], "2026-12-31", C.load_config())
        assert calls and calls[0]["end"] == "2026-12-31" and calls[0]["n"] == 1, calls
        assert acts == {"sh600000": {"date": "2026-12-31", "cash_div": 0.1,
                                     "share_mult": 1.0, "validated": True}}, acts
        return {"real_day_ok": True, "calls": calls}
    finally:
        M.get_actions_map = orig
        C.BASE, _m, _s = old
        M._BARS_MEM.clear(); M._BARS_MEM.update(_m)
        M._BARS_STAT.clear(); M._BARS_STAT.update(_s)
        K._DAY_ACT_CACHE.pop(TODAY, None)
        K._DAY_ACT_CACHE.pop("2026-12-31", None)
        shutil.rmtree(td, ignore_errors=True)


def test_actions_consol_not_truncated_by_window():
    """E（2027-01-01 生产事故）：get_actions_map 的持久合并表是全量并集，不得按调用窗口
    [start,end] 截断落盘；点时口径只由返回的 out 切片体现。

    事故：研究员跑 tools/preview_backtest.py --end 2023-12-29（窗口 2017-01-01..2023-12-29），
    旧代码 merged = {k: v for ... if start <= k <= end} 后写回 cache/actions_consol/<sym>.json
    → 8 只票丢掉 2024/2025 共 20 条公司行动。
    """
    td = tempfile.mkdtemp(prefix="act-consol-nowin-")
    old_base = C.BASE
    old_ca = C.get_ca
    try:
        C.BASE = td
        for sub in ("cache/actions", "cache/actions_consol", "cache/bars", "state"):
            os.makedirs(os.path.join(td, sub), exist_ok=True)
        sym = "sh600009"
        seed = {
            "2019-08-22": {"date": "2019-08-22", "share_mult": 1.0, "cash_div": 0.66,
                           "source": "eastmoney", "validated": True},
            "2025-08-08": {"date": "2025-08-08", "share_mult": 1.0, "cash_div": 0.3,
                           "source": "eastmoney", "validated": True},
        }
        C.atomic_write_json(os.path.join(td, "cache", "actions_consol", f"{sym}.json"),
                            {"symbol": sym, "acts": seed})

        class _StubCA:
            @staticmethod
            def load_actions(s, start, end, bars=None, refresh=False, ttl=86400, vstart=None):
                # remote 只给窗口内的新事件（2024 年一条，窗口 2017..2023 内看不到）
                return {"2022-05-06": {"date": "2022-05-06", "share_mult": 1.0, "cash_div": 0.11,
                                       "source": "eastmoney", "validated": True}}

        C.get_ca = lambda: _StubCA
        # 清空 refresh 状态，强制走「重新合并+落盘」分支
        C.atomic_write_json(os.path.join(td, "state", "actions_refreshed.json"), {})

        out = M.get_actions_map([sym], "2017-01-01", "2023-12-29", {sym: {}}, cfg=C.load_config())
        # 1) 返回给调用方的窗口切片仍严格点时（2025-08-08 不在返回里）
        assert "2025-08-08" not in out[sym], sorted(out[sym])
        assert "2019-08-22" in out[sym] and "2022-05-06" in out[sym], sorted(out[sym])
        assert all("2017-01-01" <= k <= "2023-12-29" for k in out[sym]), sorted(out[sym])
        # 2) 落盘表必须保留窗外既有事件（2025-08-08 不能被删）
        disk = json.load(open(os.path.join(td, "cache", "actions_consol", f"{sym}.json"),
                              encoding="utf-8"))["acts"]
        assert "2025-08-08" in disk, sorted(disk)
        assert {"2019-08-22", "2022-05-06", "2025-08-08"} <= set(disk), sorted(disk)
        # 3) 之后用宽窗口读回来，三个键都在（表没被删过）
        out2 = M.get_actions_map([sym], "2017-01-01", "2026-12-31", {sym: {}}, cfg=C.load_config())
        assert {"2019-08-22", "2022-05-06", "2025-08-08"} <= set(out2[sym]), sorted(out2[sym])
        return {"window_slice": sorted(out[sym]), "disk_keys": sorted(disk)}
    finally:
        C.get_ca = old_ca
        C.BASE = old_base
        shutil.rmtree(td, ignore_errors=True)


def test_production_clean():
    """生产 cache/actions* 应无 2099 残留、consol 无未来键（只看，不改）。"""
    asof = json.load(open(BASE / "state/weights.json", encoding="utf-8"))["asof"]
    loose = sorted(glob.glob(str(BASE / "cache" / "actions" / "*2099*")))
    fut = []
    for p in glob.glob(str(BASE / "cache" / "actions_consol" / "*.json")):
        d = json.load(open(p, encoding="utf-8"))
        for k in (d.get("acts") or {}):
            if k > asof:
                fut.append((os.path.basename(p), k))
    out = {"loose_2099": len(loose), "consol_future_keys": fut}
    assert not loose, out
    assert not fut, out
    return out


if __name__ == "__main__":
    res = {"get_ca_reanchor": test_get_ca_reanchor(),
           "tencent_snap_write_stays_in_base": test_tencent_snap_write_stays_in_base(),
           "prod_tq_snapshots_present": test_prod_tq_snapshots_present(),
           "future_day_skipped": test_future_day_actions_no_fetch(),
           "real_day_still_fetches": test_real_day_still_fetches(),
           "actions_consol_not_truncated_by_window": test_actions_consol_not_truncated_by_window(),
           "production_clean": test_production_clean()}
    print(json.dumps({"ok": True, "case": "actions_iso_guard", "result": res},
                     ensure_ascii=False))
