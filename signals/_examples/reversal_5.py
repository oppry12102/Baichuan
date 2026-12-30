def factor(ctx):
    """5日反转：短期跌得多得分高（显式 ts <= asof 过滤）。"""
    asof = ctx["asof"]
    out = {}
    for s in ctx.get("universe", []):
        b = [x for x in (ctx["bars"].get(s) or []) if x["ts"] <= asof]
        if len(b) >= 6 and b[-6]["close"] > 0:
            out[s] = -(b[-1]["close"] / b[-6]["close"] - 1.0)
    return out
