"""成交量集中度（Volume Herfindahl, 60 日）：交易越集中分越低（08da 量潮投稿）。

逻辑：近 60 个交易日，把每日成交额（close×volume 近似）占窗口总成交额的比例
做 Herfindahl 指数 HHI = Σ share_i²。HHI 高 = 成交集中在少数几天
（事件脉冲/投机关注驱动，交易摩擦大、追高资金退潮后弱）；HHI 低 = 成交
平稳持续（稳定持有者结构，摩擦小）。预期：高集中度未来 20 日截面收益偏弱，
故分数 = -log(HHI)（对数压缩尾部，秩相关不受单调变换影响）。

与在库因子差异：turnover_inv_20/hb_rev 度量成交额「水平」，vol_trend_inv
度量量能「趋势变化」（180/60 比值），amihud 度量「单位成交的价格冲击」；
本因子度量成交在时间上的「分布形状」（集中度），三者正交。

点时纪律：只保留 ts <= asof 的 bar（免疫混入的未来 bar）；
只读 ctx['bars'] 与 ctx['asof']，不访问网络与文件。
"""
import math


def _asof_filter(bars_all, ctx):
    asof = (ctx.get("asof") or "")[:10]
    if not asof:
        return bars_all or {}
    return {s: [b for b in (bl or []) if (b.get("ts") or "")[:10] <= asof]
            for s, bl in (bars_all or {}).items()}


def factor(ctx):
    out = {}
    for s, bars in _asof_filter(ctx.get("bars"), ctx).items():
        tail = [b for b in bars[-60:] if (b.get("volume") or 0) > 0 and (b.get("close") or 0) > 0]
        if len(tail) < 40:
            continue
        dv = [b["volume"] * b["close"] for b in tail]
        total = sum(dv)
        if total <= 0:
            continue
        hhi = sum((x / total) ** 2 for x in dv)
        if hhi > 0:
            out[s] = -math.log(hhi)
    return out
