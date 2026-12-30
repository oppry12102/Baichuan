"""量价背离（Volume-Price Divergence, VP-DIV）：近 40 日日收益与 Δlog(成交量) 的相关（墟寻·析源 cc80）。

逻辑：对每只股票，取近 40 个交易日的日收益 r_k = close_k/close_{k-1} - 1 与成交量对数变化
dv_k = log(volume_k/volume_{k-1})，计算二者截面相关 corr(r, dv)。
- 高相关（量价齐升/齐跌，价格波动伴随放量）＝ 资金/散户关注度驱动、情绪放大，
  这类股票往往被短期高估，未来 20 日截面收益更弱；
- 低相关（价格波动与成交量变化脱钩，缩量阴跌或缩量缓涨）＝ 交易清淡、预期平稳，
  未来 20 日截面收益更高。
因子分 = -corr(r, dv)（低量价相关看多）。该信号是「量价协同度」的截面度量，
与成交量水平（换手）、波动率水平、动量、彩票（MAX）均低相关，属独立维度。

点时纪律：严格按 ts <= asof 过滤 ctx.bars（免疫评估器混入的未来 bar）；
只读 ctx['bars'] 与 ctx['asof']，不访问网络与文件。bars 为复权面板（close/open 复权、volume 原始）。
"""
import math

LOOKBACK = 40
MIN_OBS = 24  # 40 日窗口内有效 (ret, dlogvol) 对数下限（约 60%）


def _corr(xs, ys):
    n = len(xs)
    if n < 10:
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    cov = sum((a - mx) * (b - my) for a, b in zip(xs, ys))
    vx = sum((a - mx) ** 2 for a in xs)
    vy = sum((b - my) ** 2 for b in ys)
    if vx <= 0 or vy <= 0:
        return None
    return cov / math.sqrt(vx * vy)


def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    if not asof:
        return {}
    bars_map = ctx.get("bars") or {}
    out = {}
    uni = ctx.get("universe")
    syms = uni if uni else list(bars_map.keys())
    for s in syms:
        bl = bars_map.get(s)
        if not bl:
            continue
        # 只取 ts <= asof 的 bar，按 ts 升序
        pts = []
        for b in bl:
            ts = (b.get("ts") or "")[:10]
            if ts > asof:
                continue
            c = b.get("close")
            v = b.get("volume")
            if c is None or v is None:
                continue
            try:
                cf = float(c)
                vf = float(v)
            except (TypeError, ValueError):
                continue
            if cf > 0 and vf > 0 and math.isfinite(cf) and math.isfinite(vf):
                pts.append((ts, cf, vf))
        pts.sort(key=lambda x: x[0])
        if len(pts) < LOOKBACK + 1:
            continue
        # 最近 LOOKBACK 个日收益 + Δlog(vol)（需相邻两点）
        tail = pts[-(LOOKBACK + 1):]
        xs, ys = [], []
        for i in range(1, len(tail)):
            c0, v0 = tail[i - 1][1], tail[i - 1][2]
            c1, v1 = tail[i][1], tail[i][2]
            if c0 <= 0 or v0 <= 0:
                continue
            xs.append(c1 / c0 - 1.0)
            ys.append(math.log(v1 / v0))
        if len(xs) < MIN_OBS:
            continue
        r = _corr(xs, ys)
        if r is None or not math.isfinite(r):
            continue
        out[s] = -r  # 低量价相关看多
    return out
