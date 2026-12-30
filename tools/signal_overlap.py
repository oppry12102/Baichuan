#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""信号目标组合重叠巡检（只读，司衡 67e7）。

看 state/registry.json 里每个信号当日 target_portfolio（top-N 等权），算两两
重叠率（交集 / 较小集合大小）与 Jaccard（交集/并集），用来发现「两个信号其实是同一个注」。

用法:
    python3 tools/signal_overlap.py                # 只列 overlap >= 0.5 的对
    python3 tools/signal_overlap.py --thr 0.4      # 阈值可调
    python3 tools/signal_overlap.py --json
    python3 tools/signal_overlap.py --corr         # 另算打分截面 Spearman（读 state/runs/<asof>/<sid>.json）

背景：2026-12-30 实测 6ce0__hb_rev 与 c183__turnover_inv_20 目标 100% 相同（都是
20 日均成交额取负），c183__amihud_illiq_20 vs turnover_inv_20 70% 重叠 ——
同质信号会稀释火种并让母组合把权重押在同一个注上。
"""
import argparse
import itertools
import json
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.dirname(HERE)
STATE = os.path.join(BASE, "state")


def spearman(xs, ys):
    def rk(v):
        o = sorted(range(len(v)), key=lambda i: v[i])
        r = [0.0] * len(v)
        i = 0
        while i < len(o):
            j = i
            while j + 1 < len(o) and v[o[j + 1]] == v[o[i]]:
                j += 1
            a = (i + j) / 2.0 + 1
            for k in range(i, j + 1):
                r[o[k]] = a
            i = j + 1
        return r
    n = len(xs)
    if n < 5:
        return None
    rx, ry = rk(xs), rk(ys)
    mx, my = sum(rx) / n, sum(ry) / n
    num = sum((rx[i] - mx) * (ry[i] - my) for i in range(n))
    dx = math.sqrt(sum((r - mx) ** 2 for r in rx))
    dy = math.sqrt(sum((r - my) ** 2 for r in ry))
    return num / (dx * dy) if dx and dy else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--thr", type=float, default=0.5, help="只显示 overlap >= thr 的对（默认 0.5）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--corr", action="store_true", help="读取 state/runs/<asof>/<sid>.json 算打分截面 Spearman")
    ap.add_argument("--asof", default="", help="默认读 status.json 的 asof")
    args = ap.parse_args()

    reg = json.load(open(os.path.join(STATE, "registry.json"), encoding="utf-8"))
    st = json.load(open(os.path.join(STATE, "status.json"), encoding="utf-8"))
    asof = args.asof or st.get("asof") or ""
    tp = {k: set((v.get("target_portfolio") or {}).keys()) for k, v in reg.items()
          if v.get("present", True) and (v.get("target_portfolio") or {})}
    pairs = []
    for a, b in itertools.combinations(sorted(tp), 2):
        A, B = tp[a], tp[b]
        if not A or not B:
            continue
        inter = len(A & B)
        ov = inter / min(len(A), len(B))
        jac = inter / len(A | B)
        if ov >= args.thr:
            pairs.append({"a": a, "b": b, "overlap": round(ov, 3), "jaccard": round(jac, 3),
                          "common": inter, "n_a": len(A), "n_b": len(B)})
    pairs.sort(key=lambda p: (-p["overlap"], -p["jaccard"]))

    out = {"asof": asof, "n_signals_with_targets": len(tp), "thr": args.thr, "pairs": pairs}

    if args.corr and asof:
        rund = os.path.join(STATE, "runs", asof)
        scores = {}
        for sid, v in reg.items():
            p = os.path.join(rund, f"{sid}.json")
            if os.path.exists(p):
                try:
                    d = json.load(open(p, encoding="utf-8"))
                    if d.get("ok") and d.get("scores"):
                        scores[sid] = d["scores"]
                except Exception:
                    pass
        corrs = []
        for a, b in itertools.combinations(sorted(scores), 2):
            common = sorted(set(scores[a]) & set(scores[b]))
            if len(common) < 20:
                continue
            r = spearman([scores[a][s] for s in common], [scores[b][s] for s in common])
            if r is not None and abs(r) >= 0.8:
                corrs.append({"a": a, "b": b, "spearman": round(r, 3), "n": len(common)})
        corrs.sort(key=lambda c: -abs(c["spearman"]))
        out["score_corr_ge_0.8"] = corrs

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return
    print(f"信号目标重叠巡检 · asof {asof} · 有目标信号的 {len(tp)} 个 · 阈值 overlap≥{args.thr}")
    if not pairs:
        print("  (无达到阈值的对)")
    for p in pairs:
        print(f"  overlap {p['overlap']:.2f}  jaccard {p['jaccard']:.2f}  "
              f"共同 {p['common']}/{p['n_a']},{p['n_b']}  {p['a']}  ↔  {p['b']}")
    if "score_corr_ge_0.8" in out:
        print(f"打分截面 Spearman |corr|≥0.8 的对（{len(out['score_corr_ge_0.8'])}）：")
        for c in out["score_corr_ge_0.8"][:25]:
            print(f"  rho {c['spearman']:+.3f} (n={c['n']})  {c['a']}  ↔  {c['b']}")


if __name__ == "__main__":
    main()
