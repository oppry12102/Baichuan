"""股本变动因子（Shares Change, 回购/增发供给端维度, 墟寻·析源 cc80）v1。

逻辑：total_shares（总股本）在回看窗内的变化率取负。回购/注销（股本减少）→ 正分
（看好）；增发/送转扩股（股本增加）→ 负分。经济机制：回购向市场传递管理层低估信号
且减少供给，增发则稀释每股价值并常伴随高估时融资；A 股回购稀缺而增发频繁，供给端
是板上动量/价值/质量/beta/流动性之外的新维度。

点时纪律：只取 date <= asof 的估值档（cache/val 按 date 升序，二分取最新档）；
回看窗 = 120 个交易日（行基，非日历日）。数据来自共享缓存
/data/share/stock-arena/factor-lab/cache/val/<sym>.json（:9500 valuation_history 预拉，
含 total_shares 与 date，只读）。

研究底稿（复权面板，非重叠 Rank IC，h=20，2018-2026，N≈101）：
- 全样本 ic=0.0176 t=1.78 pos=0.564；去最小20%市值 ic=0.0160 t=1.46（非微盘幻觉）；
- 对 mom_ep 正交残差 ic=0.0216 t=2.36（增量强于单独，信号与动量近正交）；
- 方向分解：回购组前向收益均值 0.0179 vs 宇宙 0.0056（显著跑赢），增发组 0.0030（跑输）；
- 60td t=1.03 / 250td t=1.41 均弱于 120td。
"""
import json
import os

CACHE_DIR = os.path.join(os.environ.get("STOCK_LIVE_HOME", "/data/share/stock-live"), "cache", "val")
LOOKBACK = 120  # 交易日（行基）
_cache = {}


def _load_rows(sym):
    rows = _cache.get(sym)
    if rows is not None:
        return rows
    path = os.path.join(CACHE_DIR, sym + ".json")
    try:
        d = json.load(open(path))
        rows = d.get("rows") or []
    except Exception:
        rows = []
    rows = [r for r in rows if (r.get("date") or "")[:10]]
    rows.sort(key=lambda r: (r.get("date") or "")[:10])
    _cache[sym] = rows
    return rows


def _shares_at(rows, asof, back=0):
    """返回 date<=asof 且再往前 back 行的 total_shares；不足返回 None。"""
    if not rows:
        return None
    # 线性找到最新 date<=asof 的下标（rows 升序）
    k = -1
    for i, r in enumerate(rows):
        if r["date"] <= asof:
            k = i
        else:
            break
    if k < 0:
        return None
    j = k - back
    if j < 0:
        return None
    v = rows[j].get("total_shares")
    try:
        return float(v) if v else None
    except (TypeError, ValueError):
        return None


def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    if not asof:
        return {}
    out = {}
    for s in (ctx.get("universe") or []):
        rows = _load_rows(s)
        now = _shares_at(rows, asof, 0)
        old = _shares_at(rows, asof, LOOKBACK)
        if not now or not old or old <= 0:
            continue
        out[s] = -(now / old - 1.0)
    return out
