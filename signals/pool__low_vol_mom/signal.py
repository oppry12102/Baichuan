def factor(ctx):
    """低波动调整动量：60日收益 / 60日日收益波动（显式 ts <= asof 过滤）。"""
    asof = ctx["asof"]
    out = {}
    for s in ctx.get("universe", []):
        b = [x for x in (ctx["bars"].get(s) or []) if x["ts"] <= asof]
        if len(b) < 61:
            continue
        rets = [b[i]["close"] / b[i - 1]["close"] - 1.0
                for i in range(len(b) - 59, len(b)) if b[i - 1]["close"] > 0]
        if len(rets) < 40 or b[-61]["close"] <= 0:
            continue
        m = sum(rets) / len(rets)
        sd = (sum((x - m) ** 2 for x in rets) / len(rets)) ** 0.5
        if sd > 1e-6:
            out[s] = (b[-1]["close"] / b[-61]["close"] - 1.0) / sd
    return out
