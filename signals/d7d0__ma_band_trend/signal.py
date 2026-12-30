# -*- coding: utf-8 -*-
"""MA 带择时信号拆解（d7d0 种子因子 v1）。

把「MA30 滞后带择时状态机」拆解为一个连续的截面分数，供因子库度量其截面排序质量。

信号定义（与正仓策略 ma_band_trend.py 同口径，防未来函数）：
  决策日 D 只用截至 D 收盘已知的信息：
    ma30   = 最近 30 根收盘均值（窗 [D-29, D]，含 D）
    dev    = close_D / ma30 - 1          （对均线的相对乖离）
    状态机（滞后带 h=2%）：
      空仓且 dev > +h → 转持有；持有且 dev < -h → 转空仓；带内维持。
    state ∈ {0,1}：0=空仓，1=持有（对 bars 窗重放，初值 0）。

拆解（本因子输出）：
    score = state + dev / h
  - dev/h 是「水平」分量：把乖离换算成带宽单位（1 个单位 = 一个带宽 h），
    带内 ≈ 0，上沿以上 > +1，下沿以下 < -1；
  - state 是「体制」分量：滞后带状态机（0/1），刻画当前处于持有/空仓体制。
  分数越大越看好。择时状态机即本分数在 ±1 阈值上的滞后映射：
    score 上穿 +1 → 持有；下穿 -1 → 空仓。

点时纪律：只用 ts <= asof 的 bar（即使外部误混未来 bar 也不受影响）。
沙箱纪律：只用本地 bars/ctx，不联网、不写文件。
"""

N_MA = 30      # 均线窗口（与正仓策略一致）
H = 0.02       # 滞后带半宽（2%，与正仓策略一致）


def _asof_filter(bars_all, ctx):
    """点时节律：只保留 ts <= asof 的 bar（外部误混未来 bar 也不受影响）。"""
    asof = (ctx.get("asof") or "")[:10]
    if not asof:
        return bars_all or {}
    return {s: [b for b in (bl or []) if (b.get("ts") or "")[:10] <= asof]
            for s, bl in (bars_all or {}).items()}


def _band_state(closes, n=N_MA, h=H):
    """滞后带状态机：返回截至最后一根 bar 的体制状态（0=空仓, 1=持有）。"""
    state = 0
    for i in range(len(closes)):
        if i + 1 < n:
            continue
        ma = sum(closes[i + 1 - n:i + 1]) / n
        c = closes[i]
        if state == 0 and c > ma * (1.0 + h):
            state = 1
        elif state == 1 and c < ma * (1.0 - h):
            state = 0
    return state


def factor(ctx):
    out = {}
    for s, bars in _asof_filter(ctx.get("bars"), ctx).items():
        cl = [b["close"] for b in (bars or []) if b.get("close") is not None]
        if len(cl) < N_MA:
            continue
        ma = sum(cl[-N_MA:]) / N_MA
        if ma <= 0:
            continue
        dev = cl[-1] / ma - 1.0
        state = _band_state(cl)
        out[s] = state + dev / H
    return out
