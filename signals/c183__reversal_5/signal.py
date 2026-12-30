"""5 日短期反转（近 5 日涨幅越低分越高，c183）。"""


def _asof_filter(bars_all, ctx):
    """点时节律：只保留 ts <= asof 的 bar（即使外部误混未来 bar 也不受影响）。"""
    asof = (ctx.get("asof") or "")[:10]
    if not asof:
        return bars_all or {}
    return {s: [b for b in (bl or []) if (b.get("ts") or "")[:10] <= asof] for s, bl in (bars_all or {}).items()}

def factor(ctx):
    out = {}
    for s, bars in _asof_filter(ctx.get("bars"), ctx).items():
        cl = [b["close"] for b in bars[-6:] if b.get("close")]
        if len(cl) < 6 or cl[0] <= 0:
            continue
        out[s] = -(cl[-1] / cl[0] - 1.0)
    return out
