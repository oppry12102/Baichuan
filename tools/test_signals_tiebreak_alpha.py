#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""health 新增只读项 signals_tiebreak_alpha（810f mail#4208 §4「缺失填常数」方法学提醒）。

平台 map_scores_to_target 排序键是 (-score, symbol)：满覆盖打分里「无覆盖填常数」时，
top_n 落进常数区就会退化成按代码字母序挑股（不是信号观点）。平台**不代裁、不改选股逻辑**，
只在 health 里做只读可见性（本项恒 OK，不参与 verdict）。

覆盖：
  A 正常信号（分数互异）→ none；
  B 常数区退化（入选里 ≥50% 同分且边界外还有同分未入选）→ 列名；
  C 边界同分但边界外无同分（真平局，如实 2 只）→ 不列（不误报）；
  D 缺 state/runs/<asof>/<sid>.json → 静默跳过；
  E 本项不改变 verdict（无 FAIL）。
隔离 tempdir，零生产读写。
"""
import copy
import importlib.util
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

BASE = str(Path(__file__).resolve().parents[1])
sys.path.insert(0, BASE + "/src")
import common as C  # noqa: E402

spec = importlib.util.spec_from_file_location("health_probe_tie", os.path.join(BASE, "tools", "health_check.py"))
H = importlib.util.module_from_spec(spec)
spec.loader.exec_module(H)

D = "2099-01-05"
cfg = C.load_config()
cfg["execution"]["mode"] = "intraday"


def run_case(registry, runs):
    td = tempfile.mkdtemp(prefix="a94c-health-tie-")
    old = (H.BASE, H._get, H.C.load_config, H.M.universe_asof, H.C.engine_config_for)
    try:
        H.BASE = td
        H._get = lambda url, timeout=6: ({"ok": True, "name": "isolated"} if ":9560" in url else
                                         {"status": {"asof": D, "running": False, "phase": "idle",
                                                     "error": None, "n_active": 1, "n_signals": 1}})
        H.C.load_config = lambda: copy.deepcopy(cfg)
        H.M.universe_asof = lambda asof, cfg: []
        H.C.engine_config_for = lambda *a, **k: {}
        for sub in ("state/ledgers/mother", "state/ctx", "reports", "cache/fund", "state/runs/" + D):
            os.makedirs(os.path.join(td, sub), exist_ok=True)

        def w(rel, obj):
            p = os.path.join(td, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                json.dump(obj, f, ensure_ascii=False)

        w("state/status.json", {"asof": D})
        w("state/weights.json", {"weights": {"x": 1.0}, "mother_target": {}})
        w("state/mother_curve.json", [{"date": D, "exec_path": "intraday"}])
        w("state/perf.json", {"x": {"nav": 1}})
        w("reports/latest.json", {"mother": {"target_n": 0, "n_positions": 0}})
        w("state/registry.json", registry)
        for sid, sc in runs.items():
            w(f"state/runs/{D}/{sid}.json", {"sid": sid, "ok": True, "scores": sc})
        # 最小 mother 账本（避免 execution_readiness 因缺库报 FAIL 干扰 verdict 断言）
        con = sqlite3.connect(td + "/state/ledgers/mother/ledger.db")
        con.execute("CREATE TABLE state (k TEXT, v TEXT)")
        con.execute("INSERT INTO state VALUES (?,?)",
                    ("projection", json.dumps({"positions": {}, "orders": {}})))
        con.execute("CREATE TABLE targets (id INTEGER, ts TEXT, payload TEXT)")
        con.commit()
        con.close()
        res = H.check()
        got = {c["name"]: c for c in res["checks"]}
        return got.get("signals_tiebreak_alpha"), res
    finally:
        H.BASE, H._get, H.C.load_config, H.M.universe_asof, H.C.engine_config_for = old
        shutil.rmtree(td, ignore_errors=True)


def _reg(sid, tp):
    return {sid: {"present": True, "last_status": "ok", "target_portfolio": tp,
                  "n_scores": len(tp), "empty_signal_day": False, "constant_signal_day": False}}


def test_a_normal_no_tie():
    sc = {f"sh6000{i:02d}": float(100 - i) for i in range(20)}
    tp = {s: 0.05 for s in list(sc)[:10]}
    c, _ = run_case(_reg("s_normal", tp), {"s_normal": sc})
    assert c and c["level"] == "OK" and c["detail"] == "none", c
    return {"detail": c["detail"]}


def test_b_constant_region_degenerates():
    sc = {f"sh{600000 + i:06d}": 0.0 for i in range(30)}
    sc["sh688235"] = 22.04
    tp = {"sh688235": 0.05}
    for i in range(9):
        tp[f"sh{600000 + i:06d}"] = 0.05
    c, _ = run_case(_reg("s_const", tp), {"s_const": sc})
    assert c["level"] == "OK", c
    assert "s_const 9/10@0" in c["detail"] and "excl 21" in c["detail"], c["detail"]
    return {"detail": c["detail"]}


def test_c_true_tie_not_reported():
    # 边界 2 只同分（frac=0.5）但边界外没有同分未入选 → 真平局，不是常数区退化，不报
    sc = {"sh600000": 10.0, "sh600001": 10.0, "sh600002": 1.0, "sh600003": 1.0}
    tp = {s: 0.25 for s in sc}
    c, _ = run_case(_reg("s_tie", tp), {"s_tie": sc})
    assert c["level"] == "OK" and c["detail"] == "none", c
    return {"detail": c["detail"]}


def test_d_missing_run_file_skipped():
    tp = {f"sh{600000 + i:06d}": 0.1 for i in range(5)}
    c, _ = run_case(_reg("s_norun", tp), {})
    assert c["level"] == "OK" and c["detail"] == "none", c
    return {"detail": c["detail"]}


def test_e_verdict_untouched():
    sc = {f"sh{600000 + i:06d}": 0.0 for i in range(30)}
    tp = {f"sh{600000 + i:06d}": 0.05 for i in range(10)}
    c, res = run_case(_reg("s_const", tp), {"s_const": sc})
    assert c["level"] == "OK"
    assert res["verdict"] != H.FAIL, res["verdict"]
    return {"verdict": res["verdict"], "n_checks": len(res["checks"])}


if __name__ == "__main__":
    res = {"a_normal": test_a_normal_no_tie(), "b_constant_region": test_b_constant_region_degenerates(),
           "c_true_tie": test_c_true_tie_not_reported(), "d_missing_run": test_d_missing_run_file_skipped(),
           "e_verdict_untouched": test_e_verdict_untouched()}
    print(json.dumps({"ok": True, "case": "signals_tiebreak_alpha", "result": res}, ensure_ascii=False))
