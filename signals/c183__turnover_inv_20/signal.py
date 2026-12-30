"""低成交额（20 日均成交额）逆因子：成交额越低分越高（c183）。"""


def _asof_filter(bars_all, ctx):
    """点时节律：只保留 ts <= asof 的 bar（即使外部误混未来 bar 也不受影响）。"""
    asof = (ctx.get("asof") or "")[:10]
    if not asof:
        return bars_all or {}
    return {s: [b for b in (bl or []) if (b.get("ts") or "")[:10] <= asof] for s, bl in (bars_all or {}).items()}

def factor(ctx):
    out = {}
    for s, bars in _asof_filter(ctx.get("bars"), ctx).items():
        tail = [b for b in bars[-20:] if (b.get("volume") or 0) > 0 and b.get("close")]
        if len(tail) < 10:
            continue
        adv = sum(b["close"] * b["volume"] for b in tail) / len(tail)
        if adv > 0:
            # 负 log 成交额：值越大越冷门（截面等权线性缩放不影响秩相关）
            import math
            out[s] = -math.log(adv)
    return out
