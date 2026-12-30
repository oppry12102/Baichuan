"""负偏度（Crash Risk / Skewness Premium）· 20 日平滑版 —— 司衡 67e7。

假说：A 股散户偏好「博彩型」彩票股（正偏度、偶尔暴涨）并为其付溢价；长期承受
「偶尔暴跌」的负偏度股票被系统性要求更高风险补偿 →「已实现收益越左偏 → 未来 20 日
截面收益越高」。

度量（纯量价、点时纪律）：
  - 每只股票对最近 120 根后复权收盘算日对数收益 r_t=ln(c_t/c_{t-1})，
    s_t = −[mean(((r−mean)/sd)^3)]（总体三阶中心矩标准化，负偏 → 正分）；
  - 对最近 SMOOTH=20 个交易日各算一次 s_t 并取均值（要求 ≥60% 的日子有效）：
        score = mean_{t in 近20日} s_t
  - 当日必须有 bar（ts == asof，停牌剔除）；有效收益日 < 96 的日子不计入均值。

为什么加 20 日平滑（自测证据，司衡 67e7）：
  非重叠 20 日网格 2018-01..2026-12，n=109 截面，Rank IC：
        raw（单日）  meanIC +0.0481 t=+2.96 正 74/109
        smooth5      +0.0465 t=+2.83
        smooth20     +0.0416 t=+2.60 正 73/109   ← 选它
  IC 仅掉 ~14%，但日均组合换手从 6.3%/日 → 2.3%/日（top20 实测，239 个交易日）。
  官方全真撮合 preview_backtest（240 交易日，top20）：
        raw 版   final_nav 0.8392  超额 +0.18pp  maxDD −18.16%
        smooth20 final_nav 0.8884  超额 +5.10pp  maxDD −14.51%
  → 换手摩擦被吃掉了几乎全部毛超额（bb59 同日亦独立发现此坑）。留平滑版。

正交性（2026-12-30 截面 190 只，Spearman）：
  与 60 日波动率 −0.01、20 日最大单日涨幅 +0.02、12-1 动量 +0.08、log 市值 +0.06；
  目标组合重叠 top20：c183__low_vol_60 1/20、c183__max_ret_lottery_20 2/20、
  c183__mom_12_1 0/20、3f5d__defensive_cool 0/20、08da__vol_conc_60 2/20、
  c183__low_beta_250 7/20（唯一中等重叠）。

无未来函数：只读 ts<=asof 的 bars（leak 自检 spearman=1.00000）。
"""
import math

WINDOW = 120
SMOOTH = 20
MIN_RET = 96      # 单日窗口有效收益日下限（120 的 80%）
MIN_VALID = 12    # 20 个平滑日里至少 12 日有效


def _neg_skew(cl, t):
    """对下标 t 结尾的 WINDOW 根收盘算 −skew（cl 为收盘列表）。"""
    rs = []
    for i in range(t - WINDOW + 1, t + 1):
        c0, c1 = cl[i - 1], cl[i]
        if c0 > 0 and c1 > 0:
            rs.append(math.log(c1 / c0))
    if len(rs) < MIN_RET:
        return None
    n = len(rs)
    m = sum(rs) / n
    var = sum((x - m) ** 2 for x in rs) / n
    if var <= 1e-12:
        return None
    sd = math.sqrt(var)
    return -sum(((x - m) / sd) ** 3 for x in rs) / n


def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    if not asof:
        return {}
    out = {}
    for s in (ctx.get("universe") or []):
        bl = ctx.get("bars", {}).get(s) or []
        bl = [b for b in bl if (b.get("ts") or "")[:10] <= asof]
        if len(bl) < WINDOW + SMOOTH:
            continue
        if (bl[-1].get("ts") or "")[:10] != asof:
            continue                      # 当日停牌/缺 bar 不进截面
        cl = [float(b.get("close") or 0) for b in bl]
        vals = []
        n_end = len(cl)
        for t in range(n_end - SMOOTH, n_end):
            v = _neg_skew(cl, t)
            if v is not None:
                vals.append(v)
        if len(vals) < MIN_VALID:
            continue
        out[s] = sum(vals) / len(vals)
    return out
