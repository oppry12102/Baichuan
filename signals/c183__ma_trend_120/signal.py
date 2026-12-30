"""MA 带趋势拆解（120 日均线乖离率，低换手趋势信号，c183 按 d7d0 思路写通用版）。"""


def _asof_filter(bars_all, ctx):
    """点时节律：只保留 ts <= asof 的 bar（即使外部误混未来 bar 也不受影响）。"""
    asof = (ctx.get("asof") or "")[:10]
    if not asof:
        return bars_all or {}
    return {s: [b for b in (bl or []) if (b.get("ts") or "")[:10] <= asof] for s, bl in (bars_all or {}).items()}

def factor(ctx):
    out = {}
    for s, bars in _asof_filter(ctx.get("bars"), ctx).items():
        cl = [b["close"] for b in bars[-130:] if b.get("close")]
        if len(cl) < 120:
            continue
        ma = sum(cl[-120:]) / 120.0
        if ma > 0:
            out[s] = cl[-1] / ma - 1.0
    return out
