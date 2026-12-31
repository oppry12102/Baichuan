"""前五大流通股东集中度变化——机构/大股东筹码集中（前 5 大中第 2~5 位）—— 墟寻·明鉴 810f。

论点：季报披露的**十大流通股东**里，排名第 2~5 位的流通股东（第 1 位常是控股股东/国资委/
香港中央结算(代理人) 这类长期不动的「名义老大」）合计持股占流通股比例上升，说明真正有决策
意愿的机构/产业资本在被集中买入 —— 这和第 1 位无关，更像「活钱收集筹码」。反之，第 2~5 位
合计比例下降 = 大资金派发。属筹码/持仓结构维度，与既有 17 个信号近正交（最大相关 0.175
为自家 810f__holder_conc，其余 ≤0.09）；对 10 个同伴信号 + log 市值 联合残差 h20 t 2.47。

口径（严点时，只用「公告日 NOTICE_DATE 严格 < asof」的季末快照）：
- 数据：ctx['fund_dir']/top10_hold.json（本研究员 2026-12-31 从东财 RPT_F10_EH_FREEHOLDERS
  拉取 509 只、18,606 条季末快照；每行 [NOTICE_DATE, END_DATE, r25, cr10, nnew]，r25 = 前 5 大中
  第 2~5 位合计 FREE_HOLDNUM_RATIO（占流通股 %））；
- 每个 END_DATE 取公告日最晚的一条（重述覆盖），要求相邻两个季末相距 80~100 天（约一个季度）；
- 最新快照公告日距 asof 超过 200 天视为陈旧，不打分；
- score = r25_last − r25_prev（百分点变化）；纯函数无状态，不读价格、不联网。

离线证据（复权面板 + 点时 top200 宇宙，非重叠 20 日窗口，2018–2026，106 期）：
- h20: ic 0.0245 t 2.79（h1 0.0177 / h2 0.0313，9 年 7 正；2025 −0.028）；
- h10 t 3.02（ic 0.0196）、h5 t 3.35（ic 0.0150）、h40 t 1.91（ic 0.0276）；
- 市值中性 h20 ic 0.0235 t 2.79；剔除最小 20% 市值后 t 2.48（h10 t 3.13）；
- top20 等权组合对沪深300 20 日超额 +60.5bp/期，胜率 0.538，t 1.90（9 年 6 正）；
- 对 10 个同伴信号 + log 市值 联合秩残差 h20 ic 0.0205 t 2.47（h1 0.0316 / h2 0.0095）；
- 与 20 个同伴信号截面相关：810f__holder_conc 0.175、a1de__near_high 0.085，其余 ≤0.05；
- 稳健性：相邻季（lag 2/3/4 期）ic t 2.68 / 2.87 / 2.38；相对变化 (a−b)/r25 t 2.58；
  加「新进家数」复合 (cr5 类) 后 joint 残差 t 2.24~2.47 未超过纯 r25_chg；
  改看前 10 大 (cr10_chg) t 1.75、第 6~10 位 (r610_chg) t 0.31 均弱 → 只用第 2~5 位。
"""
from __future__ import annotations

import datetime

_CACHE = {}
QE = ("03-31", "06-30", "09-30", "12-31")
STALE_DAYS = 200


def _load(ctx):
    p = ctx.get("fund_dir") or ""
    if p in _CACHE:
        return _CACHE[p]
    d = {}
    try:
        import json, os
        with open(os.path.join(p, "top10_hold.json")) as fh:
            d = json.load(fh)
        if not isinstance(d, dict):
            d = {}
    except Exception:
        d = {}
    _CACHE[p] = d
    return d


def _d(s):
    return datetime.date(int(s[:4]), int(s[5:7]), int(s[8:10]))


def _qseries(rows, asof):
    """quarter-end snapshots with notice < asof, latest notice wins per END_DATE, ascending."""
    m = {}
    if not rows:
        return []
    for r in rows:
        if not r or len(r) < 5:
            continue
        nd = str(r[0])[:10]
        ed = str(r[1])[:10]
        r25 = r[2]
        if not nd or not ed or r25 is None:
            continue
        if nd >= asof:
            continue
        if ed[5:10] not in QE:
            continue
        try:
            r25 = float(r25)
        except Exception:
            continue
        prev = m.get(ed)
        if prev is None or nd >= prev[0]:
            m[ed] = (nd, r25)
    return [(ed, m[ed][0], m[ed][1]) for ed in sorted(m)]


def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    if len(asof) < 10:
        return {}
    d = _load(ctx)
    to = d.get("to") or {}
    if not to:
        return {}
    try:
        ad = _d(asof)
    except Exception:
        return {}
    out = {}
    for s in (ctx.get("universe") or []):
        q = _qseries(to.get(s), asof)
        if len(q) < 2:
            continue
        try:
            age = (ad - _d(q[-1][1])).days
            gap = (_d(q[-1][0]) - _d(q[-2][0])).days
        except Exception:
            continue
        if age > STALE_DAYS:
            continue
        if not (80 <= gap <= 100):
            continue
        out[s] = q[-1][2] - q[-2][2]
    if len(out) < 10:
        return {}
    return out
