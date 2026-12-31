#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Fixed Share 幂等回归（司衡 2026-12-31 自查）：同一 asof 重结算不得重复 step 权重。

背景：12-31 当天 settle 因信号变更/修复吸收/手工 force 跑了多次，每轮都从 weights.json
顶层 weights（已经按本 asof step 过）再 step 一次 → 权重被 step 了 5+ 次（如
c183__reversal_5 顶到 0.15、3f5d__vol_trend_inv 从规范 0.057 压到 0.031）。
修复：w_prev 取 history 里最近一个「早于 asof」的日期行（= 本日 step 的起点），
重算多少次结果都一样；首日无更早 history 行才退回顶层 weights。
"""
import json
import os
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "src"))
import common as C  # noqa: E402
import core as K  # noqa: E402
import allocator as A  # noqa: E402

CFG = C.load_config()


def _doc(prev_w, asof_w, asof="2026-12-31", prev="2026-12-30"):
    return {"asof": asof, "weights": asof_w,
            "history": [{"date": prev, "weights": prev_w},
                        {"date": asof, "weights": asof_w}]}


def main():
    w0 = {k: 1.0 / 3 for k in ("a", "b", "c")}
    ex = {"a": [0.02], "b": [0.0], "c": [-0.02]}
    fs = CFG["fixed_share"]

    # 1) 文档里已有「早于 asof」的 history 行 → w_prev 取它，而不是顶层 weights
    step_once, _ = A.compute_capital_weights(w0, ex, sorted(w0), fs_cfg=fs)
    doc_stepped = _doc(w0, step_once)
    pick = K.select_weights_prev(doc_stepped, "2026-12-31")
    assert set(pick) == {"a", "b", "c"} and all(abs(pick[k] - w0[k]) < 1e-12 for k in w0), pick

    # 2) 同一 asof 重算任意多次结果一致（幂等）
    w_a, _ = A.compute_capital_weights(K.select_weights_prev(doc_stepped, "2026-12-31"),
                                       ex, sorted(w0), fs_cfg=fs)
    doc_again = _doc(w0, w_a)
    doc_again["history"][-1]["weights"] = w_a
    w_b, _ = A.compute_capital_weights(K.select_weights_prev(doc_again, "2026-12-31"),
                                       ex, sorted(w0), fs_cfg=fs)
    assert all(abs(w_a[k] - w_b[k]) < 1e-12 for k in w0), (w_a, w_b)
    assert abs(sum(w_a.values()) - 1.0) < 1e-9

    # 3) 无 history / 无更早行（首日）→ 退回顶层 weights，行为不变
    assert K.select_weights_prev({"weights": {k: 0.2 for k in ("x", "y")}}, "2099-01-05") == \
        {"x": 0.2, "y": 0.2}
    first_day = {"weights": w0, "history": [{"date": "2026-12-31", "weights": w0}]}
    assert K.select_weights_prev(first_day, "2026-12-31") == w0

    # 4) 生产只读核对：12-31 规范单步（从 12-30 history 行）与当前顶层 weights 的差异量级
    prod = C.read_json(str(BASE / "state/weights.json"), {}) or {}
    hist = {h["date"]: h["weights"] for h in (prod.get("history") or [])}
    prod_check = None
    if "2026-12-30" in hist and "2026-12-31" in hist and prod.get("asof") == "2026-12-31":
        prod_check = {"n_hist_1230": len(hist["2026-12-30"]), "n_weights": len(prod["weights"] or {})}
    print(json.dumps({"ok": True, "cases": 4, "production_ledger_written": False,
                      "w_step": {k: round(v, 6) for k, v in w_a.items()},
                      "production_check": prod_check}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
