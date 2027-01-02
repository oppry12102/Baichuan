#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""投稿前自检工具（无审批、纯反馈）：python3 /data/share/stock-live/tools/validate_signal.py <path/to/signal.py>

检查项（全部给出具体可读报告，不拦截任何投稿——最终上不上架只由你拷贝进 signals/ 决定）：
  1. 语法与 factor(ctx) 函数存在性；
  2. 在最新完整交易日 asof 真实 ctx 上跑打分（沙箱：禁网、内存上限、超时），统计有效打分覆盖数、NaN 丢弃、截面离散度；
  3. 未来函数行为对照：用 15 个交易日前的历史截面，混入其后 10 根未来 bar 对比打分是否改变；
  4. 目标组合映射预览（top_n 只、权重、当日可交易过滤、单票软顶）。
"""
import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(BASE, "src"))

import common as C  # noqa: E402
import market as M  # noqa: E402
import core as K  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("signal", help="signal.py 路径")
    ap.add_argument("--top-n", type=int, default=0, help="默认用信号目录 meta.json 或 20")
    ap.add_argument("--asof", default="", help="默认最近完整交易日")
    args = ap.parse_args()
    sp = os.path.abspath(args.signal)
    if not os.path.isfile(sp):
        print(json.dumps({"ok": False, "error": f"文件不存在: {sp}"}, ensure_ascii=False))
        sys.exit(2)
    code = open(sp, encoding="utf-8").read()
    try:
        compile(code, sp, "exec")
    except SyntaxError as e:
        print(json.dumps({"ok": False, "stage": "syntax", "error": str(e)}, ensure_ascii=False))
        sys.exit(1)

    cfg = C.load_config()
    asof = args.asof or M.complete_asof(cfg)[0]
    u = M.universe_asof(asof, cfg)
    u_set = set(u)
    meta = C.read_json(os.path.join(os.path.dirname(sp), "meta.json"), {}) or {}
    top_n = args.top_n
    if not top_n:
        top_n = int(meta.get("top_n") or cfg["signal"]["default_top_n"])
    sid = "validate_tmp"
    reg = {sid: {"meta": meta}}
    import tempfile
    tmpd = tempfile.mkdtemp(prefix="sl-val-")
    ctx_p = os.path.join(tmpd, "ctx.json")
    ctx = M.build_ctx(asof, universe=u, lookback=cfg["universe"]["lookback_bars"], cfg=cfg, allow_net=True)
    C.atomic_write_json(ctx_p, ctx)
    out_dir = os.path.join(tmpd, "norm_out")
    smap = {sid: sp}
    res = K.run_signals_batch(smap, reg, ctx_p, out_dir, cfg)
    r = res.get(sid) or {}
    report = {"asof": asof, "universe_n": len(u), "normal_run": {k: r.get(k) for k in ("ok", "n_out", "elapsed", "reason")}}

    if r.get("ok"):
        scores = r["scores"]
        vals = sorted(scores.values())
        report["score_stats"] = {"min": round(vals[0], 6), "median": round(vals[len(vals)//2], 6), "max": round(vals[-1], 6)}
        cov = len(set(scores) & u_set)
        report["coverage_in_universe"] = f"{cov}/{len(u)}"

    # 历史未来函数对照（只对有足够未来数据的 asof 做）
    M.ensure_bars(["sh000300"], cfg["data"]["history_start"], asof, cfg=cfg, allow_net=True)
    idx_bars = M.load_local_bars("sh000300")
    tdates = sorted(k for k in idx_bars if k <= asof)
    if len(tdates) >= 30:
        d0 = tdates[-16]
        cl_p = os.path.join(tmpd, "ctx_leak_norm.json")
        cf_p = os.path.join(tmpd, "ctx_leak_fut.json")
        C.atomic_write_json(cl_p, M.build_ctx(d0, universe=u, lookback=cfg["universe"]["lookback_bars"], cfg=cfg, allow_net=True))
        C.atomic_write_json(cf_p, M.build_ctx(d0, universe=u, lookback=cfg["universe"]["lookback_bars"], extra_future=10, cfg=cfg, allow_net=True))
        lr = K.run_signals_batch(smap, reg, cl_p, os.path.join(tmpd, "leak_out"), cfg,
                                 leak_mode=True, future_ctx_path=cf_p)
        lr_s = lr.get(sid) or {}
        report["leak_check"] = {"hist_asof": d0, "ok": lr_s.get("ok"),
                                "leak_suspect": lr_s.get("leak_suspect"),
                                "detail": lr_s.get("leak_detail") or lr_s.get("reason")}

    if r.get("ok"):
        raw_map = M.ensure_bars(list(u), asof, asof, cfg=cfg, allow_net=True)
        tp = K.map_scores_to_target(r["scores"], asof, u_set, raw_map, cfg, top_n,
                                    meta=meta)
        report["target_preview"] = {
            "top_n_cfg": top_n, "n_targets": len(tp),
            "total_weight": round(sum(tp.values()), 4),
            "top10": sorted(tp.items(), key=lambda kv: -kv[1])[:10],
        }
        report["verdict"] = "可上架（把 signal.py 放进 signals/<你的id>__<名字>/ 即可；注意 leak_suspect 必须为 False）" \
            if (not (report.get("leak_check") or {}).get("leak_suspect")) else "注意：未来函数对照未通过（疑似偷看未来数据），上架后不会分配母组合资金"
    else:
        report["verdict"] = "本次运行未产出有效打分（看 normal_run.reason），修好后再试"
    # 外部缓存的行日期语义抽查（听澜 e62e mail#4905）：未来函数对照只查 bars 混入，查不出
    # 「cache/fund 行日期早于披露日」这类前视。这里对**本信号实际引用的** cache/fund 文件
    # 调 health_check 的同一实现（只读、恒 OK、不改任何文件、不影响 verdict）。
    try:
        import health_check as HC  # tools/ 目录（脚本所在目录）在 sys.path 上
        fund_files = set(f for f in os.listdir(os.path.join(BASE, "cache", "fund")) if f.endswith(".json"))
        used = sorted(set(HC._FUND_FILE_RX.findall(code)) & fund_files)
        if used:
            _detail, _rows = HC.fund_date_semantics_report(BASE)
            report["fund_date_semantics"] = {
                "files": used,
                "note": "行日期 vs cache/fundamentals 的 NOTICE_DATE；earlier_than_notice>0 = 前视嫌疑，"
                        "unverifiable = 超出 cache/fundamentals 现有报告期（不猜）",
                "rows": [{k: r[k] for k in ("file", "kind", "verified", "earlier_than_notice",
                                            "later_or_beyond_statutory", "unverifiable", "examples")}
                         for r in _rows if r["file"] in used]}
    except Exception as e:  # noqa: BLE001
        report["fund_date_semantics"] = {"error": f"{type(e).__name__}: {e}"[:200]}

    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
