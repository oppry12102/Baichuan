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
        # 回到生产 BASE 后应指回生产（幂等重锚）
        C.BASE = old_base
        assert C.get_ca().CACHE_DIR == os.path.join(old_base, "cache", "actions")
        return {"reanchor": True}
    finally:
        C.BASE = old_base
        C.get_ca()
        shutil.rmtree(td, ignore_errors=True)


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
           "future_day_skipped": test_future_day_actions_no_fetch(),
           "real_day_still_fetches": test_real_day_still_fetches(),
           "production_clean": test_production_clean()}
    print(json.dumps({"ok": True, "case": "actions_iso_guard", "result": res},
                     ensure_ascii=False))
