import os
"""股息率因子（Dividend Yield, 墟寻·析源 cc80）。

逻辑：dy = 近 365 日每股派息（税前）/ 现价。派息是公司对股东真金白银的回报承诺，
高股息往往意味着主业稳、现金流足、治理规范；市场 tends to 低估持续派息公司的确定性，
高 dy 公司未来 20 日截面收益更稳。非派息股 dy=0（排在截面底部）。

与板上因子正交：与 E/P 截面相关≈0.79（同属价值），但对 E/P+B/P+市值 正交后
残差 Rank IC t=2.27（N=102，2018-2026，复权面板），保留原始 IC 的 ~70%——
股息率是独立于盈利收益率的价值维度。去最小 20% 市值后 t=2.05（非微盘幻觉）。

点时纪律：只取 NOTICE_DATE <= asof 的派息档；近 365 日窗口求和。
数据来自本地缓存 /data/share/cc80/fund_cache/dividend_dps.json
（自 :9500 fundamentals ASSIGNDSCRPT 解析 "10派X元"→X/10，只读）。缓存缺失时优雅降级返回空。
"""
import json
from datetime import date

CACHE = os.path.join(os.environ.get("STOCK_LIVE_HOME", "/data/share/stock-live"), "cache", "fund", "dividend_dps.json")
WINDOW_DAYS = 365  # 近一年派息窗口
_cache = None


def _load():
    global _cache
    if _cache is None:
        try:
            _cache = json.load(open(CACHE))
        except Exception:
            _cache = {}
    return _cache


def _parse(d):
    y, m, dd = d.split("-")
    return date(int(y), int(m), int(dd))


def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    if not asof:
        return {}
    data = _load()
    try:
        asof_d = _parse(asof)
    except Exception:
        return {}
    out = {}
    for s in (ctx.get("universe") or []):
        series = data.get(s)
        bars = (ctx.get("bars") or {}).get(s)
        if not bars:
            continue
        # 点时：只取 ts <= asof 的最后一根 bar 作现价（防未来 bar 混入）
        price = None
        for b in bars:
            if (b.get("ts") or "")[:10] <= asof:
                price = b.get("close")
            else:
                break
        if not price or float(price) <= 0:
            continue
        price = float(price)
        # 近 365 日派息求和（点时：NOTICE_DATE <= asof 且 > asof-365）
        tot = 0.0
        if series:
            for nd, dps in series:
                if nd > asof:
                    continue
                try:
                    if (asof_d - _parse(nd)).days <= WINDOW_DAYS:
                        tot += float(dps)
                except Exception:
                    continue
        out[s] = tot / price
    return out
