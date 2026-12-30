"""52周新高邻近度（George–Hwang 锚点效应）——观澜 a1de。

score = close_t / max(close over 过去 252 个该股交易日)。路径型锚点指标，
区别于 12-1 动量（区间收益）与 MA120 乖离（均值距离）。全量显式过滤 ts <= asof。
"""
from __future__ import annotations
import datetime
import math


def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    if not asof:
        return {}
    bars = ctx.get("bars") or {}
    out = {}
    try:
        cut = datetime.date.fromisoformat(asof)
    except Exception:
        return {}
    for s in ctx.get("universe") or []:
        bl = sorted(
            (b for b in (bars.get(s) or [])
             if (b.get("ts") or "")[:10] <= asof and b.get("close") and b["close"] > 0),
            key=lambda b: b["ts"][:10])
        if len(bl) < 200:
            continue
        try:
            if (cut - datetime.date.fromisoformat(bl[-1]["ts"][:10])).days > 10:
                continue
        except Exception:
            continue
        cl = [float(b["close"]) for b in bl]
        hi = max(cl[-252:])
        if hi > 0:
            out[s] = cl[-1] / hi
    return out
