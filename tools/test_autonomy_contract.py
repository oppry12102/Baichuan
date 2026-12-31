#!/usr/bin/env python3
"""Isolated regression test for the signal autonomy contract (meta-driven decisions).

Never touches production ledgers: all Engine instances are opened in a temp
directory with temporary SQLite files.  Covers:
  A. map_scores_to_target weighting equal/score/rank + top_n + target_exposure 0
  B. single-name cap + meta max_single_target (sub-engine cap auto-relaxed)
  C. pure weighted mother synthesis (no forced top-up to 92%)
  D. zero-target submission sells existing positions (allow_zero_target path)
  E. constant (all-equal) scores are accepted and keep working as equal weight
  F. get_engine without meta keeps the signal's own meta engine params
"""
import json
import os
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(BASE, "src"))

import common as C  # noqa: E402
import core as K  # noqa: E402
import allocator as A  # noqa: E402

cfg = C.load_config()
u = ["a", "b", "c", "d", "e"]
u_set = set(u)
raw = {s: {"2026-12-30": {"close": 10.0}} for s in u}
scores = {"a": 5.0, "b": 4.0, "c": 3.0, "d": 2.0, "e": 1.0}


def approx(x, y, tol=1e-6):
    return abs(x - y) <= tol


# A. weighting modes / exposure / top_n
tp_eq = K.map_scores_to_target(scores, "2026-12-30", u_set, raw, cfg, 2, meta={"weighting": "equal"})
assert set(tp_eq) == {"a", "b"} and all(approx(v, 0.095) for v in tp_eq.values()), tp_eq
tp_sc = K.map_scores_to_target(scores, "2026-12-30", u_set, raw, cfg, 5,
                               meta={"weighting": "score", "target_exposure": 0.25})
assert approx(sum(tp_sc.values()), 0.25), tp_sc
assert tp_sc["a"] > tp_sc["b"] > tp_sc["c"], tp_sc
tp_rk = K.map_scores_to_target(scores, "2026-12-30", u_set, raw, cfg, 5,
                               meta={"weighting": "rank", "target_exposure": 0.25})
assert approx(sum(tp_rk.values()), 0.25) and tp_rk["a"] > tp_rk["b"] > tp_rk["c"], tp_rk
tp_zero = K.map_scores_to_target(scores, "2026-12-30", u_set, raw, cfg, 3, meta={"target_exposure": 0.0})
assert tp_zero == {}, tp_zero
# equal weight is per-name capped at 0.095; 4 names -> 0.38 even if 0.5 requested
tp_half = K.map_scores_to_target(scores, "2026-12-30", u_set, raw, cfg, 4, meta={"target_exposure": 0.5})
assert approx(sum(tp_half.values()), 0.38, 1e-5), tp_half
tp_half2 = K.map_scores_to_target(scores, "2026-12-30", u_set, raw, cfg, 5,
                                  meta={"target_exposure": 0.5, "max_single_target": 0.25})
assert approx(sum(tp_half2.values()), 0.5, 1e-5), tp_half2
tp_big = K.map_scores_to_target(scores, "2026-12-30", u_set, raw, cfg, 2,
                                meta={"max_single_target": 0.25, "target_exposure": 0.8})
assert approx(sum(tp_big.values()), 0.5, 1e-6) and max(tp_big.values()) <= 0.25 + 1e-9, tp_big
tp_big4 = K.map_scores_to_target(scores, "2026-12-30", u_set, raw, cfg, 4,
                                 meta={"max_single_target": 0.25, "target_exposure": 0.8})
assert approx(sum(tp_big4.values()), 0.8, 1e-5), tp_big4
# single-name cap redistributes without exceeding declared exposure
tp_cap = K.map_scores_to_target(scores, "2026-12-30", u_set, raw, cfg, 3,
                                meta={"weighting": "score", "max_single_target": 0.1, "target_exposure": 0.9})
assert all(v <= 0.1 + 1e-9 for v in tp_cap.values()) and sum(tp_cap.values()) <= 0.9 + 1e-6, tp_cap

# B. synthesize_mother_target is a pure weighted average (no top-up)
m = A.synthesize_mother_target({"x": 0.5, "y": 0.5},
                               {"x": {"a": 0.1, "b": 0.2}, "y": {"b": 0.1}})
assert set(m) == {"a", "b"} and approx(m["a"], 0.05) and approx(m["b"], 0.15), m
m0 = A.synthesize_mother_target({"x": 1.0}, {"x": {}})
assert m0 == {}, m0

# C/D/E/F: isolated engines in a temp ledger root
with tempfile.TemporaryDirectory(prefix="sl-autonomy-test-") as td:
    old_led, old_cache = K.LEDGERS_DIR, dict(K._ENG_CACHE)
    K.LEDGERS_DIR, K._ENG_CACHE = os.path.join(td, "ledgers"), {}
    _orig_load_meta = K.load_meta
    # simulate a signal whose meta.json declares max_single_target=0.25 on disk
    K.load_meta = lambda sdir: ({"max_single_target": 0.25}
                                if os.path.basename(sdir.rstrip("/")) == "sig_fake"
                                else _orig_load_meta(sdir))
    try:
        meta = {"max_single_target": 0.25}
        e = K.get_engine("sig_fake", "sig", cfg, meta=meta)
        assert approx(e.cfg["max_single_weight"], 0.255, 1e-5), e.cfg["max_single_weight"]
        # F. no-meta call must not reset the cap back to the global 0.10
        e2 = K.get_engine("sig_fake", "sig", cfg)
        assert e2 is e
        assert approx(e.cfg["max_single_weight"], 0.255, 1e-5), e.cfg["max_single_weight"]
        # engine accepts a 0.25 single-name target when meta asked for it
        for d, px in (("2026-12-30", 10.0),):
            e.feed_bars([{"symbol": s, "ts": f"{d}T15:00:00", "open": px, "high": px,
                          "low": px, "close": px, "volume": 1e8, "prev_close": px}
                         for s in ("sh600000", "sh600001")])
        ok, info = K.submit_signal_targets(e, "sig_fake", "2026-12-30",
                                           {"sh600000": 0.25, "sh600001": 0.2})
        assert ok, info
        # D. zero target must clear the target (no buys), i.e. target accepted and nobody held
        for o in list(e.orders.values()):
            if o.get("state") == "open":
                e.cancel_order(o["order_id"])
        e.feed_bars([{"symbol": "sh600000", "ts": "2026-12-31T09:30:00", "open": 10.0,
                      "high": 10.0, "low": 10.0, "close": 10.0, "volume": 1e8, "prev_close": 10.0},
                     {"symbol": "sh600001", "ts": "2026-12-31T09:30:00", "open": 10.0,
                      "high": 10.0, "low": 10.0, "close": 10.0, "volume": 1e8, "prev_close": 10.0}])
        assert e.pos, "expected synthetic open fills"
        # 2026-12-31（a1de mail#858）：建仓当日持仓 avail=0（T+1），零目标受理后不能挂必然
        # insufficient_avail 的卖单；下一交易日解冻后由持续对账（target_absent_reconcile）清仓。
        # 先喂一根 2027-01-04 的 bar 让 T+1 解冻，再提交零目标 → 必须出现全部持仓的卖单。
        e.feed_bars([{"symbol": s_, "ts": "2027-01-04T09:30:00", "open": 10.0, "high": 10.0,
                      "low": 10.0, "close": 10.0, "volume": 1e8, "prev_close": 10.0}
                     for s_ in ("sh600000", "sh600001")])
        ok2, info2 = K.submit_signal_targets(e, "sig_fake", "2027-01-04", {}, allow_redecide=True)
        assert ok2, info2
        sells = [o for o in e.orders.values() if o.get("state") == "open" and o.get("side") == "sell"]
        assert sells, "zero target must create sell orders for all positions"
        assert {o["symbol"] for o in sells} == set(e.pos), (sells, list(e.pos))
        assert not any(o.get("side") == "buy" and o.get("state") == "open" for o in e.orders.values())
        # 建仓当日（avail=0）提交零目标：受理但不挂卖单、无 insufficient_avail 过期（合法未达）
        e3 = K.get_engine("sig_fake2", "sig", cfg, meta=meta)
        for d, px in (("2026-12-30", 10.0),):
            e3.feed_bars([{"symbol": s_, "ts": f"{d}T15:00:00", "open": px, "high": px,
                           "low": px, "close": px, "volume": 1e8, "prev_close": px}
                          for s_ in ("sh600000", "sh600001")])
        ok3, info3 = K.submit_signal_targets(e3, "sig_fake2", "2026-12-30",
                                             {"sh600000": 0.25, "sh600001": 0.2})
        assert ok3, info3
        e3.feed_bars([{"symbol": s_, "ts": "2026-12-31T09:30:00", "open": 10.0, "high": 10.0,
                       "low": 10.0, "close": 10.0, "volume": 1e8, "prev_close": 10.0}
                      for s_ in ("sh600000", "sh600001")])
        assert e3.pos, "expected synthetic open fills"
        ok4, info4 = K.submit_signal_targets(e3, "sig_fake2", "2026-12-31", {}, allow_redecide=True)
        assert ok4, info4
        sells3 = [o for o in e3.orders.values() if o.get("state") == "open" and o.get("side") == "sell"]
        n_exp = e3.db.execute("SELECT count(*) FROM events WHERE type='ORDER_EXPIRED' "
                              "AND json_extract(payload,'$.reason')='insufficient_avail'").fetchone()[0]
        assert not sells3 and n_exp == 0, ("T+1 锁定日零目标不应挂卖单/过期", sells3, n_exp)
    finally:
        for eng in K._ENG_CACHE.values():
            try:
                eng.db.close()
            except Exception:
                pass
        K.LEDGERS_DIR, K._ENG_CACHE = old_led, old_cache
        K.load_meta = _orig_load_meta

# E. constant scores -> ok=True, constant=True, scores preserved; maps to top_n equal weight
import subprocess  # noqa: E402
td = tempfile.mkdtemp(prefix="sl-const-test-")
sp = os.path.join(td, "const_sig.py")
with open(sp, "w") as f:
    f.write("def factor(ctx):\n    return {s: 1.0 for s in ctx['universe']}\n")
ctxp = os.path.join(td, "ctx.json")
json.dump({"asof": "2026-12-30", "universe": u, "bars": {}}, open(ctxp, "w"))
res = K.run_signals_batch({"t": sp}, {"t": {"meta": {}}}, ctxp, os.path.join(td, "out"), cfg)
r = res["t"]
assert r.get("ok") and r.get("constant") and r.get("n_out") == len(u), r
tp = K.map_scores_to_target(r["scores"], "2026-12-30", u_set, raw, cfg, 2, meta={})
assert len(tp) == 2 and all(approx(v, 0.095) for v in tp.values()), tp

print(json.dumps({"ok": True, "checks": ["weighting", "exposure", "max_single_target",
                                         "mother_synthesis", "zero_target_clear",
                                         "constant_scores", "meta_engine_params_kept"],
                  "production_ledger_written": False}, ensure_ascii=False, indent=2))
