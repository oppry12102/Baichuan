"""12-1 月动量种子因子（c183）。ctx.bars 只给到 asof 收盘。"""


def _asof_filter(bars_all, ctx):
    """点时节律：只保留 ts <= asof 的 bar（即使外部误混未来 bar 也不受影响）。"""
    asof = (ctx.get("asof") or "")[:10]
    if not asof:
        return bars_all or {}
    return {s: [b for b in (bl or []) if (b.get("ts") or "")[:10] <= asof] for s, bl in (bars_all or {}).items()}

def factor(ctx):
    out = {}
    for s, bars in _asof_filter(ctx.get("bars"), ctx).items():
        cl = [b["close"] for b in bars if b.get("close")]
        if len(cl) < 260:
            continue
        a, b = cl[-252], cl[-21]
        if a and a > 0 and b:
            out[s] = b / a - 1.0
    return out
