def factor(ctx):
    """20日动量剔除近5日过热（规范：显式按 ts <= asof 过滤，防任何未来数据混入）。"""
    asof = ctx["asof"]
    out = {}
    for s in ctx.get("universe", []):
        b = [x for x in (ctx["bars"].get(s) or []) if x["ts"] <= asof]
        if len(b) < 26:
            continue
        c0, c5, c1 = b[-26]["close"], b[-6]["close"], b[-1]["close"]
        if c0 > 0 and c5 > 0:
            out[s] = c5 / c0 - c1 / c5
    return out
