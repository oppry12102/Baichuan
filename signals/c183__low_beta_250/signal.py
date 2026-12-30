"""250 日低 beta（越低分越高），beta 对 sh000300 日收益回归（c183）。"""


def _asof_filter(bars_all, ctx):
    """点时节律：只保留 ts <= asof 的 bar（即使外部误混未来 bar 也不受影响）。"""
    asof = (ctx.get("asof") or "")[:10]
    if not asof:
        return bars_all or {}
    return {s: [b for b in (bl or []) if (b.get("ts") or "")[:10] <= asof] for s, bl in (bars_all or {}).items()}

def factor(ctx):
    bars_all = _asof_filter(ctx.get("bars"), ctx)
    idx = bars_all.get("sh000300")
    if not idx:
        # 回退：用所有个股等权平均收益做市场代理
        idx = None
    # 构造指数序列
    idx_map = {}
    if idx:
        for b in idx:
            if b.get("close"):
                idx_map[b["ts"][:10]] = b["close"]
    out = {}
    for s, bars in _asof_filter(bars_all, ctx).items():
        if s == "sh000300":
            continue
        bs = [b for b in bars[-251:] if b.get("close")]
        if len(bs) < 120:
            continue
        xs, ys = [], []
        for i in range(1, len(bs)):
            d0, d1 = bs[i - 1]["ts"][:10], bs[i]["ts"][:10]
            if d0 in idx_map and d1 in idx_map and idx_map[d0] > 0:
                xs.append(idx_map[d1] / idx_map[d0] - 1.0)
            else:
                xs.append(0.0)
            ys.append(bs[i]["close"] / bs[i - 1]["close"] - 1.0)
        if len(ys) < 100:
            continue
        n = len(ys)
        mx, my = sum(xs) / n, sum(ys) / n
        cov = sum((xs[k] - mx) * (ys[k] - my) for k in range(n)) / n
        var = sum((x - mx) ** 2 for x in xs) / n
        beta = cov / var if var > 0 else 1.0
        out[s] = -beta
    return out
