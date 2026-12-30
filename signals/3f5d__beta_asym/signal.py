"""Beta 非对称性（Beta Asymmetry）：下行 beta − 上行 beta（3f5d）。

逻辑：以沪深300（sh000300，ctx.bars 中由库统一附带）为市场基准，用近 90 个交易日
分别估计个股在上行日（市场收益 > 0）与下行日（市场收益 < 0）的 beta。
- 下行 beta 相对上行 beta 低（比值差为负）的股票，在市场下跌时跌得少、上涨时跟得上，
  具备「防御性上涨弹性」，未来 20 日截面收益更高；
- 反之，上涨弹性低、下跌弹性高（即「涨不动、跌得狠」）的股票未来相对走弱。
该指标捕捉的是 beta 的方向性结构，而非 beta 的绝对水平（低 beta 因子），
与低 beta 因子截面相关较低。

点时纪律：严格按 ts <= asof 过滤 ctx.bars（免疫评估器混入的未来 bar）；
只读 ctx['bars'] 与 ctx['asof']，不访问网络与文件。
"""
import math

LOOKBACK = 90
INDEX_SYM = "sh000300"


def _daily_returns(bl, asof):
    """从 ≤asof 的 bars 中按 ts 顺序计算日收益 dict {ts: ret}。"""
    pts = []
    for b in bl or []:
        ts = (b.get("ts") or "")[:10]
        if asof and ts > asof:
            continue
        c = b.get("close")
        if c is None:
            continue
        try:
            cf = float(c)
        except (TypeError, ValueError):
            continue
        if cf > 0 and math.isfinite(cf):
            pts.append((ts, cf))
    pts.sort(key=lambda x: x[0])
    out = {}
    for i in range(1, len(pts)):
        if pts[i][0] <= asof and pts[i - 1][0] < pts[i][0]:
            out[pts[i][0]] = pts[i][1] / pts[i - 1][1] - 1.0
    return out


def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    bars_map = ctx.get("bars") or {}
    if not asof or INDEX_SYM not in bars_map:
        return {}
    mkt_ret = _daily_returns(bars_map[INDEX_SYM], asof)
    if len(mkt_ret) < LOOKBACK + 5:
        return {}
    # 取最近 LOOKBACK 个有指数收益的交易日
    dates = sorted(mkt_ret.keys())[-LOOKBACK:]
    dset = set(dates)
    mkt_sub = {d: mkt_ret[d] for d in dates}
    up_d = [d for d in dates if mkt_sub[d] > 0]
    dn_d = [d for d in dates if mkt_sub[d] < 0]
    if len(up_d) < 12 or len(dn_d) < 12:
        return {}

    def _beta(y_vals, x_vals):
        n = len(y_vals)
        my = sum(y_vals) / n
        mx = sum(x_vals) / n
        cov = sum((y - my) * (x - mx) for y, x in zip(y_vals, x_vals)) / (n - 1)
        var = sum((x - mx) ** 2 for x in x_vals) / (n - 1)
        if var <= 0:
            return None
        return cov / var

    out = {}
    uni = ctx.get("universe")
    syms = uni if uni else list(bars_map.keys())
    for s in syms:
        if s == INDEX_SYM:
            continue
        sret = _daily_returns(bars_map.get(s), asof)
        uy = [sret[d] for d in up_d if d in sret]
        ux = [mkt_sub[d] for d in up_d if d in sret]
        dy = [sret[d] for d in dn_d if d in sret]
        dx = [mkt_sub[d] for d in dn_d if d in sret]
        if len(uy) < 12 or len(dy) < 12:
            continue
        bu = _beta(uy, ux)
        bd = _beta(dy, dx)
        if bu is not None and bd is not None and math.isfinite(bu) and math.isfinite(bd):
            out[s] = bd - bu
    return out
