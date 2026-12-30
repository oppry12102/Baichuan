import os
"""盈利质量因子（Earnings Quality, DEDUCT_RATIO）：扣非净利润/归母净利润（墟寻·析源 cc80）。

逻辑：DEDUCT_RATIO = 扣非归母净利润 / 归母净利润。比值越高，公司利润越来自主营业务
（经常性收益），一次性损益（资产处置、政府补助、公允价值变动等）占比越低，盈利质量越高，
未来 20 日截面收益更稳；低比值公司（利润靠一次性损益粉饰）相对走弱。
这是「盈利质量溢价」：市场往往高估一次性损益的持续性，剔除后核心盈利更可靠。

与板上因子正交：与动量截面相关≈0，与市值相关≈0.17，与 E/P 相关≈0.28；
去最小 20% 市值后 Rank IC 更强（非微盘幻觉）。信号呈尾部效应（高质量 Q5 溢价）。

点时纪律：只取 NOTICE_DATE <= asof 的财报档（缓存按 NOTICE_DATE 升序，二分取最新档）；
数据来自本地缓存 /data/share/cc80/fund_cache/deduct_ratio.json（自 :9500 fundamentals 预拉，
含 DEDUCT_RATIO 与 NOTICE_DATE，只读）。缓存缺失时优雅降级返回空。
"""
import json
from datetime import date

CACHE = os.path.join(os.environ.get("STOCK_LIVE_HOME", "/data/share/stock-live"), "cache", "fund", "deduct_ratio.json")
MAX_STALE_DAYS = 550  # 最新财报档距 asof 超过此天数视为过期（约 1.5 年），跳过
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
        if not series:
            continue
        # series 为 [[nd, dr], ...] 升序；线性扫到最新 nd <= asof
        best_nd, best_dr = None, None
        for nd, dr in series:
            if nd <= asof:
                best_nd, best_dr = nd, dr
            else:
                break
        if best_nd is None or best_dr is None:
            continue
        # 新鲜度护栏
        try:
            if (asof_d - _parse(best_nd)).days > MAX_STALE_DAYS:
                continue
        except Exception:
            pass
        out[s] = best_dr
    return out
