"""Capitulation Avoidance（缩量下跌回避，Capitulation）：近 5 日「缩量下跌日」计数取负（3f5d）。

逻辑：对每个股票，取最近 6 个交易日收盘（后复权）与成交量，计算 5 个日收益 r_k 与 5 个
日量变 dv_k。若某日 r_k<0 且 dv_k<0（价跌且量缩），记为一个「缩量下跌日」。
- 近 5 日「缩量下跌日」越多，说明股价在无人接盘的阴跌中持续走弱（承接弱、抛压未释放），
  未来 5 日截面收益越低；
- 反之「缩量下跌日」越少（0~1 个），未来 5 日相对更强。
因子取负计数：分数越大（缩量下跌日越少）越看好。

机制上区别于短周期反转（reversal_5 已死）与低波动：它刻画的是「下跌的量能结构」，
即阴跌（缩量下跌，承接弱）vs 恐慌下跌（放量下跌，换手充分）。与库内现有因子截面相关低。

点时纪律：只读 ctx['bars']（已按 ts<=asof 截断）与 ctx['universe']，不访问网络与文件；
对每只股票取最近 6 个有效 bar（停牌缺口自然跳过），不足 6 个则跳过。
"""
import math

WINDOW = 5  # 近 5 日（需 6 个 bar 算 5 个收益/量变）


def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    bars_map = ctx.get("bars") or {}
    if not asof:
        return {}
    uni = ctx.get("universe")
    syms = uni if uni else list(bars_map.keys())
    out = {}
    for s in syms:
        bl = bars_map.get(s)
        if not bl:
            continue
        pts = []
        for b in bl:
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
            if not (cf > 0) or not math.isfinite(cf):
                continue
            v = b.get("volume")
            pts.append((ts, cf, v))
        if len(pts) < WINDOW + 1:
            continue
        pts.sort(key=lambda x: x[0])
        recent = pts[-(WINDOW + 1):]
        down_count = 0
        for k in range(1, len(recent)):
            _, c0, v0 = recent[k - 1]
            _, c1, v1 = recent[k]
            if c0 <= 0:
                continue
            r = c1 / c0 - 1.0
            if v0 is None or v1 is None:
                continue
            try:
                v0f = float(v0); v1f = float(v1)
            except (TypeError, ValueError):
                continue
            if v0f <= 0:
                continue
            dv = v1f / v0f - 1.0
            if r < 0 and dv < 0:
                down_count += 1
        out[s] = -float(down_count)
    return out
