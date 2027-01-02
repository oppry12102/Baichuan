#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""线上核验（只读）：settle 之后，用真实 ctx 复算「带 supp」与「无 supp」两套分数，
与引擎 state/runs/<asof>/<sid>.json 逐只比对。用于回答「宿主机引擎是否真的读到了
local_state/ann_supp.json」——这是 maxdiff=0.0 的等价性核验**无法**回答的问题
（12-31 时 supp 的公告 date>=asof，两边都等于无 supp 的结果，0 差异是假安慰）。

用法：python3 verify_supp_live.py [asof]   （缺省取 state/ctx 里最新 ctx 的 asof）
      python3 verify_supp_live.py --expect 2027-01-04
      --expect：若最新 ctx 的 asof 还不等于该日期（settle 未跑/失败），直接判 pending，
                不再用旧 ctx 得出「无法判定」并把当天标记成已核验（否则真正的接线核验会被永久跳过）。
判定：
  engine == with_supp 且 != no_supp  → 接线确认
  engine == no_supp                  → 宿主机没读到 supp（或 supp 全部 date>=asof），需排查
  engine != 两者                     → 打印差异明细（通常是 supp 在 settle 之后又被抓取更新）
"""
import glob
import importlib.util
import json
import os
import sys

BASE = "/data/share/stock-live"
SIGS = [("4741__evt_first", BASE + "/signals/4741__evt_first/signal.py"),
        ("4741__evt_subst", BASE + "/signals/4741__evt_subst/signal.py")]


def load(path, tag):
    spec = importlib.util.spec_from_file_location(tag, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main():
    argv = sys.argv[1:]
    expect = None
    if "--expect" in argv:
        i = argv.index("--expect")
        expect = argv[i + 1]
        del argv[i:i + 2]
    asof = argv[0] if argv else None
    ctxp = sorted(glob.glob(BASE + "/state/ctx/ctx_*.json"))[-1]
    ctx = json.load(open(ctxp))
    asof = asof or ctx["asof"]
    print("ctx=%s asof=%s expect=%s" % (ctxp, asof, expect))
    if expect and asof != expect:
        print("== 引擎尚无 %s 的 ctx（最新 ctx asof=%s）：settle 未跑或失败 → pending，本次不判定接线" % (expect, asof))
        return 0
    for sid, path in SIGS:
        rp = "%s/state/runs/%s/%s.json" % (BASE, asof, sid)
        if not os.path.exists(rp):
            print("== %s: 引擎尚无 %s 的 run 结果（未 settle）" % (sid, asof))
            continue
        eng = (json.load(open(rp)).get("scores") or {})
        mw = load(path, "w_" + sid)
        sc_w = mw.factor(dict(ctx))
        mn = load(path, "n_" + sid)
        mn._SUPP = {}
        sc_n = mn.factor(dict(ctx))
        common = sorted(set(eng) & set(sc_w) & set(sc_n))
        dw = max((abs(float(eng[s]) - sc_w[s]) for s in common), default=None)
        dn = max((abs(float(eng[s]) - sc_n[s]) for s in common), default=None)
        nchg = sum(1 for s in common if abs(sc_w[s] - sc_n[s]) > 1e-9)
        print("== %s n=%d | maxdiff(engine,with)=%s | maxdiff(engine,no)=%s | supp 改变分数的股票=%d"
              % (sid, len(common), dw, dn, nchg))
        if nchg == 0:
            print("   supp 对本次 asof 无影响（全部 date>=asof 或为空）→ 本次无法判定接线")
        elif dw is not None and dw < 1e-9:
            print("   ✔ 接线确认：引擎分数 == 带 supp 复算，且与无 supp 不同")
        elif dn is not None and dn < 1e-9:
            print("   ✘ 引擎分数 == 无 supp 复算 → 宿主机没读到 supp，需排查路径/权限/时间戳")
        else:
            bad = sorted(((abs(float(eng[s]) - sc_w[s]), s) for s in common), reverse=True)[:8]
            print("   ? 引擎与两套复算都不一致，差异 top8:", [(s, round(float(eng[s]) - sc_w[s], 4)) for _, s in bad])


if __name__ == "__main__":
    sys.exit(main())
