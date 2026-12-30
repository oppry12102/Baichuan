"""量能冷却度（Volume Cooldown）：近 180 日均量 / 近 60 日均量（3f5d）。

逻辑：中长期量能相对近季放大的股票（资金正在流入、交易活跃升温）未来 20 日
截面收益偏弱；反之，量能相对自身长期水平冷却的股票未来 20 日相对走强。
与低波动/低换手水平类因子不同，本因子度量「量能的趋势变化」（自身时序比值），
对截面成交量绝对水平做了自归一（消除市值/换手率水平差异）。

点时纪律：严格按 ts <= asof 过滤 ctx.bars（免疫评估器混入的未来 bar）；
只读 ctx['bars'] 与 ctx['asof']，不访问网络与文件。
"""
import math

LOOKBACK_LONG = 180
LOOKBACK_SHORT = 60
MIN_VALID = 100  # 长窗口至少 100 个有效交易日成交量，过滤长期停牌/新股


def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    bars_map = ctx.get("bars") or {}
    uni = ctx.get("universe")
    syms = uni if uni else list(bars_map.keys())
    out = {}
    for s in syms:
        bl = bars_map.get(s) or []
        # 点时过滤：只保留 ts <= asof 的 bar
        pts = []
        for b in bl:
            ts = (b.get("ts") or "")[:10]
            if asof and ts > asof:
                continue
            v = b.get("volume")
            c = b.get("close")
            if v is None or c is None:
                continue
            try:
                vf = float(v)
                cf = float(c)
            except (TypeError, ValueError):
                continue
            if vf > 0 and cf > 0 and math.isfinite(vf) and math.isfinite(cf):
                pts.append(vf)
        if len(pts) < MIN_VALID + LOOKBACK_SHORT:
            continue
        pts = pts[-LOOKBACK_LONG:]
        if len(pts) < LOOKBACK_LONG:
            continue
        v_long = sum(pts) / len(pts)
        v_short = sum(pts[-LOOKBACK_SHORT:]) / LOOKBACK_SHORT
        if v_short > 0 and v_long > 0:
            out[s] = v_long / v_short
    return out
