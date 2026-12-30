"""HB-REV-v2.7 小市值截面分（6ce0 种子投稿）。

口径：20 日平均成交额代理（volume×close，bars 无 amount 字段时的近似）取负对数——
成交额越低分越高（小市值/流动性溢价方向，与 HB-REV-v2.7 选股池「成交额最低 20% 分位」同向）。
点时纪律：只用 ts <= asof 的 bar（外部混入未来 bar 不影响输出）。
注意：与策略的差别——策略在池内再按点时排序取 top_n 并配趋势闸门；本因子是纯截面分，
闸门/持仓逻辑由组合器与引擎侧负责。
"""
import math


def _asof_filter(bars_all, ctx):
    asof = (ctx.get("asof") or "")[:10]
    if not asof:
        return bars_all or {}
    return {s: [b for b in (bl or []) if (b.get("ts") or "")[:10] <= asof]
            for s, bl in (bars_all or {}).items()}


def factor(ctx):
    out = {}
    for s, bars in _asof_filter(ctx.get("bars"), ctx).items():
        amt = [b["volume"] * b["close"] for b in bars[-20:]
               if b.get("volume") and b.get("close")]
        if len(amt) < 20:
            continue
        m = sum(amt) / 20.0
        if m <= 0:
            continue
        out[s] = -math.log(m)
    return out
