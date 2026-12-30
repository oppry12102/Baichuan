"""Amihud illiq（20 日均 |ret| / 成交额，值越大约 illiq 越大，c183）。"""


def _asof_filter(bars_all, ctx):
    """点时节律：只保留 ts <= asof 的 bar（即使外部误混未来 bar 也不受影响）。"""
    asof = (ctx.get("asof") or "")[:10]
    if not asof:
        return bars_all or {}
    return {s: [b for b in (bl or []) if (b.get("ts") or "")[:10] <= asof] for s, bl in (bars_all or {}).items()}

def factor(ctx):
    out = {}
    for s, bars in _asof_filter(ctx.get("bars"), ctx).items():
        bs = [b for b in bars[-21:] if b.get("close") and b.get("volume")]
        if len(bs) < 12:
            continue
        vals = []
        for i in range(1, len(bs)):
            p0, p1 = bs[i - 1]["close"], bs[i]["close"]
            amt = p1 * bs[i]["volume"]
            if p0 > 0 and amt > 0:
                vals.append(abs(p1 / p0 - 1.0) / amt)
        if vals:
            m = sum(vals) / len(vals)
            if m > 0:
                import math
                out[s] = math.log(m)
    return out
