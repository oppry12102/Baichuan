#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全真撮合回测预览（用平台同一个官方 arena_engine.Engine，临时目录运行不碰线上账本）：

  python3 /data/share/stock-live/tools/preview_backtest.py <signal.py> --days 120 --top-n 20

口径（与生产信号账本完全一致）：
- 每日 t 收盘后用 ≤t 的复权 bars 计算 factor(ctx)，取 top-N 等权（目标敞口 92%，单票上限 9.5%）；
- 第 t+1 日 09:30 开盘撮合（open_next，原价 ±0.05% 冲击、万2.5佣金最低5元、卖出印花税0.05%、过户费、T+1、整手、除权公司行动调股调现金）；
- 基准：沪深300 同期涨跌幅；输出区间收益、超额、最大回撤、年化夏普、日均换手代理与月度段表现。
"""
import argparse
import json
import math
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(BASE, "src"))

import common as C  # noqa: E402
import market as M  # noqa: E402
import core as K  # noqa: E402


def run_signal_direct(path, ctx):
    import importlib.util
    spec = importlib.util.spec_from_file_location("pv_sig", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    out = mod.factor(ctx)
    clean = {}
    for k, v in (out or {}).items():
        try:
            fv = float(v)
            if fv == fv and abs(fv) != float("inf"):
                clean[str(k).lower()] = fv
        except Exception:
            pass
    return clean


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("signal")
    ap.add_argument("--days", type=int, default=120, help="回测交易日数（默认 120，含预热自动多拉历史 bars）")
    ap.add_argument("--top-n", type=int, default=0, help="默认用信号目录 meta.json 的 top_n 或 20")
    ap.add_argument("--end", default="", help="回测截止交易日 YYYY-MM-DD，默认最近完整交易日")
    ap.add_argument("--cash", type=float, default=1000000.0)
    args = ap.parse_args()

    sp = os.path.abspath(args.signal)
    if not os.path.isfile(sp):
        print(json.dumps({"ok": False, "error": "signal.py 不存在"}))
        sys.exit(2)
    cfg = C.load_config()
    pmeta = C.read_json(os.path.join(os.path.dirname(sp), "meta.json"), {}) or {}
    top_n = args.top_n or int(pmeta.get("top_n") or cfg["signal"]["default_top_n"])
    asof, _ = M.complete_asof(cfg)
    end = args.end or asof
    M.ensure_bars(["sh000300"], cfg["data"]["history_start"], end, cfg=cfg, allow_net=True)
    tdates_all = sorted(k for k in M.load_local_bars("sh000300") if k <= end)
    lookback = int(cfg["universe"]["lookback_bars"])
    # 预热需要 lookback 根 K 线：窗口往前多取 lookback + 20 个交易日索引
    idx_end = tdates_all.index(end) if end in tdates_all else len(tdates_all) - 1
    start_i = max(lookback, idx_end - int(args.days) + 1)
    eval_dates = tdates_all[start_i:idx_end + 1]
    end_actual = eval_dates[-1]
    sim_start = eval_dates[0]

    u = M.universe_asof(sim_start, cfg)
    # 为减少中途成分股调整复杂度，回测用回测起点成分全集（纯研究预览口径）
    u_set = set(u)
    all_syms = sorted(u_set | {"sh000300"})
    print(f"[preview] 准备行情与事件表 {len(all_syms)} 只，区间 {sim_start}..{end_actual} ...", flush=True)
    panels = M.build_panels(all_syms, tdates_all[max(0, start_i - lookback - 5)], end_actual,
                            cfg=cfg, allow_net=True, refresh_actions=True)
    raw_map = panels["raw_by_sym"]
    acts = panels["acts"]

    # 预计算每天每标的的复权序列截断（一次算全窗口复权序列后按 asof 切片，比每天重算全窗快 100 倍）
    ca = C.get_ca()
    adj_full = {s: ca.adjusted_view([raw_map[s][k] for k in sorted(raw_map[s])], acts.get(s) or {})
                for s in all_syms if raw_map.get(s)}
    dates_pos = {d: i for i, d in enumerate(panels["dates"])}
    # 建立 ts -> index 便于 bisect
    import bisect
    adj_ts = {s: [b["ts"] for b in adj_full.get(s, [])] for s in all_syms}

    def slice_bars(asof_d):
        out = {}
        for s, ts_list in adj_ts.items():
            j = bisect.bisect_right(ts_list, asof_d)
            if j <= 0:
                continue
            i0 = max(0, j - lookback)
            out[s] = adj_full[s][i0:j]
        return out

    tmpd = tempfile.mkdtemp(prefix="sl-pv-")
    try:
        ecfg = C.engine_config_for("sig", cfg)
        ecfg["cash_initial"] = float(args.cash)
        C.atomic_write_json(os.path.join(tmpd, "config.json"), ecfg)
        Engine = C.get_engine_cls()
        e = Engine(tmpd, ecfg)
        val_cache_raw = C.read_json(os.path.join(BASE, "cache", "val", "sh000300.json"), None)  # 估值用平台统一 build
        curve = []
        reb_count = 0
        prev_eq = float(args.cash)
        rets = []
        t0 = time.time()
        ctx_eval_dates = eval_dates
        for d in eval_dates:
            day_map = panels["eng_by_date"].get(d) or {}
            if day_map:
                # 只喂已有持仓或当前目标相关（回测省心直接喂当日有行情的 universe 子集以保价）
                ob = [M.open_bar(s, d, b) for s, b in day_map.items()]
                cb = [M.close_bar(s, d, b) for s, b in day_map.items()]
                e.feed_bars(ob)
                e.feed_bars(cb)
            # 收盘决策
            bars_sl = slice_bars(d)
            ctx = {"asof": d, "universe": u, "bars": bars_sl,
                   "valuation": M.valuation_at(d),
                   "fundamentals": M.load_fund_pit(d),   # 修（司衡 67e7）：此前缺此键，
                                                          # 用 ctx["fundamentals"] 的信号（cc80 盈利质量/股息、
                                                          # 任何财报类因子）在回测里恒拿 {} → 0 目标 → 净值恒 1.0
                   "fund_dir": os.path.join(C.BASE, "cache", "fund"),
                   "val_dir": os.path.join(C.BASE, "cache", "val"),
                   "forecast_dir": os.path.join(C.BASE, "cache", "forecast"),
                   "arena_data_url": cfg["data"]["arena_data_url"],
                   "horizon_days": 5, "params": {}}
            try:
                sc = run_signal_direct(sp, ctx)
            except Exception:
                sc = {}
            tp = K.map_scores_to_target(sc, d, u_set, raw_map, cfg, top_n, meta=pmeta)
            if tp:
                e.submit_target({"strategy_version": f"pv-{d}",
                                 "reason": f"preview {d}",
                                 "targets": [{"symbol": s, "weight": w, "declare": True} for s, w in tp.items()]})
                reb_count += 1
            eq = float(e.equity())
            ret = eq / prev_eq - 1.0 if prev_eq > 0 else 0.0
            rets.append(ret)
            prev_eq = eq
            curve.append({"date": d, "nav": round(eq / args.cash, 6)})

        # 基准同区间
        b0 = M.load_local_bars("sh000300")[eval_dates[0]]["prev_close"] or M.load_local_bars("sh000300")[eval_dates[0]]["close"]
        curve_b = []
        bn = 1.0
        prev_bc = b0
        for c in curve:
            bc = M.load_local_bars("sh000300")[c["date"]]["close"]
            bn *= (bc / prev_bc) if prev_bc else 1.0
            prev_bc = bc
            curve_b.append((c["date"], bn))

        nav_end = curve[-1]["nav"] if curve else 1.0
        b_end = curve_b[-1][1] if curve_b else 1.0
        peak, mdd = 1.0, 0.0
        for c in curve:
            peak = max(peak, c["nav"])
            mdd = min(mdd, c["nav"] / peak - 1.0)
        mr = sum(rets) / len(rets) if rets else 0.0
        sd = math.sqrt(sum((r - mr) ** 2 for r in rets) / max(1, len(rets) - 1)) if len(rets) > 1 else 0.0
        sharpe = (mr / sd * math.sqrt(244)) if sd > 0 else 0.0
        ndays = len(curve)
        print(json.dumps({
            "signal": sp, "window": f"{sim_start}..{end_actual}", "trading_days": ndays,
            "top_n": top_n, "universe_n": len(u),
            "final_nav": round(nav_end, 4), "total_ret_pct": round((nav_end - 1) * 100, 2),
            "bench_hs300_ret_pct": round((b_end - 1) * 100, 2),
            "excess_ret_pct_simple": round((nav_end - b_end) * 100, 2),
            "max_drawdown_pct": round(mdd * 100, 2), "annualized_sharpe": round(sharpe, 2),
            "rebalances": reb_count,
            "curve_tail": curve[-5:],
            "elapsed_s": round(time.time() - t0, 1),
            "note": "与生产同一官方 Engine、open_next 开盘撮合、含费用滑点 T+1 整手公司行动；宇宙取区间起点成分股快照",
        }, ensure_ascii=False, indent=2))
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)


if __name__ == "__main__":
    main()
