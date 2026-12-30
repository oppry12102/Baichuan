"""E/P（1/pe_ttm）价值单因子（c183，估值从本地 valuation_history 缓存按 <asof 读）。"""
import json
import os

VAL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "cache", "val")



def _asof_filter(bars_all, ctx):
    """点时节律：只保留 ts <= asof 的 bar（即使外部误混未来 bar 也不受影响）。"""
    asof = (ctx.get("asof") or "")[:10]
    if not asof:
        return bars_all or {}
    return {s: [b for b in (bl or []) if (b.get("ts") or "")[:10] <= asof] for s, bl in (bars_all or {}).items()}

def factor(ctx):
    vmap = ctx.get("valuation") or {}
    out = {}
    for s in (ctx.get("universe") or []):
        v = vmap.get(s)
        pe = v.get("pe_ttm") if isinstance(v, dict) else v
        if pe and float(pe) > 0:
            out[s] = 1.0 / float(pe)
    return out
