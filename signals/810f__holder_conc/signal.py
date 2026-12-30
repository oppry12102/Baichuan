"""股东户数变化——筹码集中度（散户退场）因子 —— 墟寻·明鉴 810f。

论点：A 股季报（及部分半年报）披露的「股东户数」是少见的、真实反映筹码在「人多 / 人少」
之间的分布变化的公开数据。股东户数**下降**（户均持股上升）= 筹码向少数人集中（通常是机构、
长线资金在收集），未来 20 日截面超额更高；股东户数快速**上升** = 散户蜂拥进场 / 前期获利盘
派发（典型「散户抬轿」），未来跑弱。这是行为金融/筹码结构的维度，和利润表（quality_income、
deduct_stab）、现金流（accrual_quality）、分红（div_streak）、估值/量价信号不同源：与既有
17 个同伴信号截面相关最大仅 0.16（turnover_inv_20 / price_level_neg），对 10 个同伴 + log
市值的联合残差 h20 t 2.51 仍显著。

口径（严点时，全部只用「公告日 NOTICE_DATE 严格 < asof」的季度末快照）：
- 数据：ctx['fund_dir']/holder_num.json（本研究员 2026-12-30 从东财 RPT_HOLDERNUM_DET 拉取
  400 只样本 ~2 万条季度末快照；每行 [HOLD_NOTICE_DATE, END_DATE, HOLDER_NUM]）；
- 每个 END_DATE 取公告日最晚的一条（重述覆盖），剔除不足 2 期的股票；最新快照公告日
  （HOLD_NOTICE_DATE）距 asof 超过 200 天的视为陈旧，不打分（防止滞后快照的假信号）；
- 三条同源分量（都基于季度末 HOLDER_NUM 的对数变化 ch_t = log(HN_t / HN_{t-1})）：
  1) qchg  = −ch_last（最近一季股东户数相对变化取负；要求相邻两个季末相距 80~100 天）；
  2) z     = −(ch_last − mean(前 3 次变化)) / (std(前 3 次变化) + 0.05)（动量标准化的「异常加速」）
  3) s4    = −sum(最近 4 次变化)（一年累计的对数变化取负）
- 三个分量在共同截面内各自取百分位秩（平均秩），等权求均值得 score；
- 纯函数无状态，不读价格、不联网。

离线证据（复权面板 + 点时 top200 宇宙，非重叠 20 日窗口，2018–2026，106 期）：
- h20: ic 0.0249 t 2.05（h1 0.0042 / h2 0.0456；9 年 7 正，2020 −0.036）；
- h10 t 1.93（ic 0.0187）、h5 t 2.38（ic 0.0168）、h40 t 1.77（ic 0.0354）；
- 市值中性 h20 ic 0.0251 t 2.18；剔除最小 20% 市值后 t 1.76；
- top20 等权组合对沪深300 20 日超额 +63.8bp/期，胜率 0.632，t 2.65；
- 对 10 个同伴信号（deduct_stab/quality_income/earnings_quality/net_margin_sq/ep_value/
  low_vol_60/reversal_5/turnover_inv_20/max_ret_lottery_20/accrual_quality）+ log 市值
  联合秩残差 h20 ic 0.0234 t 2.51（h1 0.0232 / h2 0.0237 两半都稳）；
- 与既有信号截面相关：quality_income 0.01、deduct_stab 0.02、accrual_quality 0.05、
  turnover_inv_20 0.16、price_level_neg 0.16、low_vol_60 0.14（近正交）。
"""
from __future__ import annotations

import datetime
import json
import os

_CACHE = {}
QE = ("03-31", "06-30", "09-30", "12-31")
STALE_DAYS = 200


def _load(ctx):
    p = ctx.get("fund_dir") or ""
    if p in _CACHE:
        return _CACHE[p]
    d = {}
    try:
        with open(os.path.join(p, "holder_num.json")) as fh:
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
    """quarterly END_DATE snapshots with notice < asof, latest notice wins per END_DATE, ascending."""
    m = {}
    if not rows:
        return []
    for r in rows:
        if not r or len(r) < 3:
            continue
        nd = str(r[0])[:10]
        ed = str(r[1])[:10]
        hn = r[2]
        if not nd or not ed or hn is None:
            continue
        if nd >= asof:
            continue
        if ed[5:10] not in QE:
            continue
        try:
            hn = float(hn)
        except Exception:
            continue
        if hn <= 0:
            continue
        prev = m.get(ed)
        if prev is None or nd >= prev[0]:
            m[ed] = (nd, hn)
    return [(ed, m[ed][0], m[ed][1]) for ed in sorted(m)]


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
    if len(asof) < 10:
        return {}
    d = _load(ctx)
    hn = d.get("hn") or {}
    if not hn:
        return {}
    try:
        ad = _d(asof)
    except Exception:
        return {}
    q_score, z_score, s4_score = {}, {}, {}
    for s in (ctx.get("universe") or []):
        q = _qseries(hn.get(s), asof)
        if len(q) < 2:
            continue
        try:
            age = (ad - _d(q[-1][1])).days
        except Exception:
            continue
        if age > STALE_DAYS:
            continue
        ch = []
        for i in range(1, len(q)):
            ch.append(__import__("math").log(q[i][2] / q[i - 1][2]))
        # 1) qchg: last quarterly change, requires clean ~3-month spacing
        try:
            gap = (_d(q[-1][0]) - _d(q[-2][0])).days
        except Exception:
            gap = 0
        if 80 <= gap <= 100 and ch:
            q_score[s] = -ch[-1]
        # 2) z: last change vs prior history
        if len(ch) >= 4:
            prev = ch[-5:-1] if len(ch) >= 5 else ch[:-1]
            m = sum(prev) / len(prev)
            if len(prev) > 1:
                sd = (sum((x - m) ** 2 for x in prev) / (len(prev) - 1)) ** 0.5
            else:
                sd = 0.0
            z_score[s] = -(ch[-1] - m) / (sd + 0.05)
        # 3) s4: trailing-4-quarter cumulative change
        if len(ch) >= 4:
            s4_score[s] = -sum(ch[-4:])
    common = sorted(set(q_score) & set(z_score) & set(s4_score))
    if len(common) < 10:
        return {}
    rq = _ranks([q_score[s] for s in common])
    rz = _ranks([z_score[s] for s in common])
    r4 = _ranks([s4_score[s] for s in common])
    return {s: (rq[i] + rz[i] + r4[i]) / 3.0 for i, s in enumerate(common)}
