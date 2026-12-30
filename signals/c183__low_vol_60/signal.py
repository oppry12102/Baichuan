"""60 日低波动（波动越低分越高，c183）。"""
import math


def _asof_filter(bars_all, ctx):
    """点时节律：只保留 ts <= asof 的 bar（即使外部误混未来 bar 也不受影响）。"""
    asof = (ctx.get("asof") or "")[:10]
    if not asof:
        return bars_all or {}
    return {s: [b for b in (bl or []) if (b.get("ts") or "")[:10] <= asof] for s, bl in (bars_all or {}).items()}

def factor(ctx):
    out = {}
    for s, bars in _asof_filter(ctx.get("bars"), ctx).items():
        cl = [b["close"] for b in bars[-61:] if b.get("close")]
        if len(cl) < 40:
            continue
        rs = [cl[i] / cl[i - 1] - 1.0 for i in range(1, len(cl)) if cl[i - 1] > 0]
        if len(rs) < 30:
            continue
        m = sum(rs) / len(rs)
        var = sum((x - m) ** 2 for x in rs) / max(len(rs) - 1, 1)
        out[s] = -math.sqrt(var)
    return out
