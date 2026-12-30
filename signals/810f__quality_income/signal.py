"""质量回报稳态（Quality-Income Compound）——墟寻·明鉴 810f。

论点：把两条相互独立、来自不同财务维度的「可持续性」证据合成一个组合：
  (A) 扣非占比稳定性：近 8 期 DEDUCT_RATIO 的标准差取负 —— 利润主要来自主业、
      不靠一次性损益且逐期稳定（盈利质量维度）；
  (B) 连续分红年数：按自然年连续分红年数 + 0.5*min(1, 最近年度DPS/0.2) —— 现金流
      真实、治理有连续回报股东的纪律（股东回报维度）。
二者的共同点是「长期可持续性」而非单期景气，但一个来自利润表、一个来自分配记录；
逐期截面相关约 0.28，合成后对既有价值(EP 0.66)/股息率(0.62)/低波(0.45)方向有部分重叠但
时间分布更均衡：106 个非重叠 20 日窗口 top20 等权超额 +64.6bp/期（前半 +45.2bp、后半
+84.0bp；7/9 年为正，2020 -1bp、2025 -107bp 是唯二回撤年），优于两个子信号单独使用。
合成方式（截面秩相加，等权，普适不调参）：
  score(s) = rank(-std(DEDUCT_RATIO, 近8期)) + rank(div_streak(s))
两端都在当日 universe 交集内各自排名（并列取均秩；极值用排名不受量纲影响）。
缺失任一条数据的股票不入分（不补零，避免「无数据=高质量」）。
严格点时：fundamentals 二次过滤 NOTICE_DATE < asof；dividend_dps 仅取 date < asof。
纯函数无状态，不读价格、不联网。
"""
import json
import os

_DPS_CACHE = {}


def _rd(r):
    return str(r.get("REPORTDATE") or "")[:10]


def _nd(r):
    return str(r.get("NOTICE_DATE") or r.get("REPORTDATE") or "")[:10]


def _load_dps(ctx):
    p = ctx.get("fund_dir") or ""
    if p in _DPS_CACHE:
        return _DPS_CACHE[p]
    d = {}
    try:
        with open(os.path.join(p, "dividend_dps.json")) as fh:
            d = json.load(fh)
        if not isinstance(d, dict):
            d = {}
    except Exception:
        d = {}
    _DPS_CACHE[p] = d
    return d


def _ranks(vals):
    n = len(vals)
    order = sorted(range(n), key=lambda i: vals[i])
    r = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and vals[order[j + 1]] == vals[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            r[order[k]] = avg
        i = j + 1
    return r


def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    if not asof:
        return {}
    uni = ctx.get("universe") or []
    funds = ctx.get("fundamentals") or {}
    dps = _load_dps(ctx)
    if not dps:
        return {}
    pr = ctx.get("params") or {}
    try:
        k = int(pr.get("k", 8))
        max_stale = int(pr.get("max_stale", 2))
    except Exception:
        k, max_stale = 8, 2
    try:
        asof_y = int(asof[:4])
    except Exception:
        return {}

    # --- leg A: negative std of DEDUCT_RATIO over last k pit reports ---
    qa = {}
    for s in uni:
        rows = funds.get(s) or []
        pit = [r for r in rows if _nd(r) and _nd(r) < asof]
        if len(pit) < k:
            continue
        pit.sort(key=_rd)
        vals = [min(2.0, max(0.0, float(r.get("DEDUCT_RATIO"))))
                for r in pit if r.get("DEDUCT_RATIO") is not None]
        if len(vals) < k:
            continue
        v = vals[-k:]
        m = sum(v) / len(v)
        var = sum((x - m) ** 2 for x in v) / (len(v) - 1)
        qa[s] = -(var ** 0.5)

    # --- leg B: consecutive dividend years ---
    qb = {}
    for s in uni:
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
        amt = float(byy[ys[-1]])
        qb[s] = float(streak) + 0.5 * min(1.0, max(0.0, amt) / 0.2)

    common = [s for s in uni if s in qa and s in qb]
    if len(common) < 10:
        return {}
    ra = _ranks([qa[s] for s in common])
    rb = _ranks([qb[s] for s in common])
    return {s: ra[i] + rb[i] for i, s in enumerate(common)}
