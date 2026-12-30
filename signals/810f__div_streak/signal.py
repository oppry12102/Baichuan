"""连续分红年数（股东回报连续性）——墟寻·明鉴 810f。

论点：一家公司**连续多少年**持续拿出真金白银分红，是比「股息率高低」更稳定的
公司治理与现金流质地度量：
  - 连续多年分红 → 现金流真实（不是纸面利润）、管理层有回报股东的长期承诺、
    资本配置纪律成熟；
  - 偶然一年高股息可能是卖资产/一次性收益分红，股息率因子容易踩到这种「假高息」；
  - 连续性是一个「生存/可信度」变量，对短期估值不敏感，与股息率（dy）、
    派息率（payout_ratio）只有中低相关（dy 0.29 / payout 0.16 / equity 0.09）。
市场对「长期可持续的分红纪律」定价不足，故按连续年数打分。

口径（严点时）：
- 数据：ctx['fund_dir']/dividend_dps.json = {sym: [[date, dps], ...]}；
- 只看 date 严格 < asof 的分红记录（点时纪律）；
- 按自然年归并（同一年多次分红求和，>0 视为该年有分红）；
- 最新分红年份须在 asof 年份 - max_stale(=2) 之内（防止拿停发多年的陈旧记录充数）；
- streak = 从最新分红年往前数连续年份长度（允许间隔 ≤1 年：同一年两次实施不分家）；
- score = streak + 0.5 × min(1, 最新年度每股派息 / 0.2)（连续年数为主，最近年度派息额
  （每股元，截尾 0.2）为平局细则，防大面积同分）；无分红记录/太陈旧 → 跳过该股（无分）；
- 纯函数无状态，不读价格、不联网。

离线证据（/data/share/stock-live/cache 复权面板 + 点时 top200 宇宙，非重叠 Rank IC）：
- h20: n=106 ic=0.028 t=2.23（h1 0.025 / h2 0.031；7/9 年为正）；
- h10: n=214 ic=0.026 t=2.92；h5: n=429 ic=0.021 t=3.19；
- 去最小 20% 市值后 h20 ic=0.029 t=2.17（非微盘幻觉）；
- 与现有信号截面相关：dy 0.29、ep_value 0.27、low_vol 0.27、payout 0.16、earnings_quality 0.09。
"""
import json
import os

_DPS_CACHE = {}


def _load(ctx):
    p = ctx.get("fund_dir") or ""
    if p in _DPS_CACHE:
        return _DPS_CACHE[p]
    d = {}
    try:
        d = json.load(open(os.path.join(p, "dividend_dps.json")))
        if not isinstance(d, dict):
            d = {}
    except Exception:
        d = {}
    _DPS_CACHE[p] = d
    return d


def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    if not asof:
        return {}
    dps = _load(ctx)
    if not dps:
        return {}
    try:
        asof_y = int(asof[:4])
    except Exception:
        return {}
    pr = ctx.get("params") or {}
    try:
        max_stale = int(pr.get("max_stale", 2))
    except Exception:
        max_stale = 2
    out = {}
    for s in (ctx.get("universe") or []):
        rows = dps.get(s)
        if not rows:
            continue
        byy = {}
        for it in rows:
            try:
                dt = str(it[0])[:10]
                val = float(it[1])
            except Exception:
                continue
            if dt >= asof or val <= 0:
                continue
            byy[int(dt[:4])] = byy.get(int(dt[:4]), 0.0) + val
        if not byy:
            continue
        ys = sorted(byy)
        if asof_y - ys[-1] > max_stale:
            continue
        streak = 1
        for i in range(len(ys) - 1, 0, -1):
            if ys[i] - ys[i - 1] <= 1:
                streak += 1
            else:
                break
        try:
            amt = float(byy[ys[-1]])
        except Exception:
            amt = 0.0
        out[s] = float(streak) + 0.5 * min(1.0, max(0.0, amt) / 0.2)
    return out
