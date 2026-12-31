"""行业级前五大流通股东集中度变化（行业筹码收集）—— 墟寻·明鉴 810f。

论点：逐股看「十大流通股东里第 2~5 位合计持股占流通股比例的变化」（810f__top10_conc 的原料）
是筹码向机构/产业资本集中的信号；而机构吸筹往往在**行业/板块**层面成批发生（同一个行业
好几只票的流通筹码同时被收走）。把个股的变化值在 EM2016 一级行业上取均值，得到「哪个行业
的筹码正在被收集」——一个行业轮动/筹码流维度。

口径（严点时，绝不偷看）：
- 数据 1：ctx['fund_dir']/top10_hold.json（季度十大流通股东快照；每行
  [NOTICE_DATE, END_DATE, r25, cr10, nnew]，r25 = 前 5 大中第 2~5 位合计 FREE_HOLDNUM_RATIO %）；
- 数据 2：ctx['fund_dir']/industry.json（EM2016 一级行业名）；
- 每只票的季度序列：只保留 END_DATE 为季末、NOTICE_DATE 严格 < asof 的行，同 END_DATE 取公告日最晚；
  **最新快照公告日距 asof 超过 200 天视为陈旧不打分**；要求相邻两个季末日期差 80~100 天；
- 个股基础分 b = r25_last − r25_prev（百分点变化，与 810f__top10_conc 完全同口径）；
- **行业分 = 该一级行业内所有有基础分的股票 b 的均值**，要求该行业至少 4 只有分；
  行业不足 4 只的股票给全局 b 均值（中性，不参与行业押注）；
- 组内按 b 降序加极小名次罚项 −0.001×r（确定性 tie-break + 把 top20 在同一行业内略微打散）；
- 纯函数无状态，不读价格、不联网。

离线证据（复权面板 + 点时 top200 宇宙，非重叠 20 日窗口，2018–2026，n=106 期）：
- 个股层面（f-score = 行业分）h20: ic 0.0450 t 3.07（h1 0.0264 / h2 0.0636），avg_obs 194.2；
  h10 t 2.85、h5 t 1.99、h40 t 3.31；剔除最小 20% 市值 ex_micro ic 0.0419 t 2.63；
  top20−其余 spread +119.7bp t 2.10（lam=0.001）；lam∈[0, 0.003] 结果稳定（t 2.96~3.07）；
- **行业层面（~16 组/期的组级诚实检验，cands93 group）IC 0.0589 t 2.27**（h1 0.0472 / h2 0.0706）；
  中位数聚合 min4：0.0265/1.52（弱）；min5 0.0449/3.01、min6 0.0434/2.84 → 均值聚合是主线；
- **对池内 46 信号 + log 市值联合秩残差 h20 ic 0.0473 t 3.06（h1 0.0347 / h2 0.0598）**；
  对 810f__ind_instflow + log 市值残差 0.0321 t 2.22；对 810f__top10_conc + log 市值残差 0.0394 t 2.77；
- 与池内截面最大 |rho| 0.291（810f__top10_conc，同原料不同粒度）、0.270（810f__ind_instflow）、
  0.106（810f__inst_flow），其余 ≤0.05；
- top20 等权对沪深300 20 日超额 +123.5bp/期，胜率 0.575，t 2.33；
  分年（bp）：2018 −84、2019 +84、2020 +390、2021 +34、2022 −41、2023 +291、2024 +1、2025 +139、2026 +310
  （7/9 年正；2018/2022 弱）；
- top20 平均覆盖 2.48 个一级行业（因组内罚项 0.001 轻微打散；若 lam=0 会更集中）。

失效模式（如实报备）：
- 季频因子：同一份季报被连续 ~3 个 20 日窗口复用 → t 值有 ~√3 自相关放大，按 30 个独立季打折看；
- 行业分类为当前口径（重组/更名个股以 2026 年行业归属为准，轻微前视）；
- 行业级 IC 只有 ~16 组/期，组级检验功效有限；2018 熊市为负（风格暴露）；
- 行业数与 `810f__ind_instflow` 相关 0.27，是同一家族（行业级资金/筹码流）的第二条腿。
"""
from __future__ import annotations

import json
import os
from datetime import date

_CACHE = {}
QE = ("03-31", "06-30", "09-30", "12-31")
STALE_DAYS = 200
MIN_IND = 4
LAM = 0.001


def _load(ctx):
    p = ctx.get("fund_dir") or ""
    if p in _CACHE:
        return _CACHE[p]
    to, ind = {}, {}
    try:
        with open(os.path.join(p, "top10_hold.json")) as fh:
            j = json.load(fh)
        if isinstance(j, dict) and isinstance(j.get("to"), dict):
            to = j["to"]
    except Exception:
        to = {}
    try:
        with open(os.path.join(p, "industry.json")) as fh:
            j = json.load(fh)
        if isinstance(j, dict) and isinstance(j.get("ind"), dict):
            ind = j["ind"]
    except Exception:
        ind = {}
    _CACHE[p] = (to, ind)
    return _CACHE[p]


def _d(s):
    return date(int(s[:4]), int(s[5:7]), int(s[8:10]))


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
    to, ind = _load(ctx)
    if not to:
        return {}
    try:
        ad = _d(asof)
    except Exception:
        return {}
    uni = ctx.get("universe") or []
    base = {}
    for s in uni:
        q = _qseries(to.get(s), asof)
        if len(q) < 2:
            continue
        try:
            age = (ad - _d(q[-1][1])).days
            gap = (_d(q[-1][0]) - _d(q[-2][0])).days
        except Exception:
            continue
        if age > STALE_DAYS or not (80 <= gap <= 100):
            continue
        base[s] = q[-1][2] - q[-2][2]
    if len(base) < 20:
        return {}
    gm = sum(base.values()) / len(base)
    by = {}
    for s in base:
        k = ind.get(s)
        if not k:
            continue
        by.setdefault(k, []).append(s)
    out = {}
    for k, ss in by.items():
        if len(ss) < MIN_IND:
            continue
        m = sum(base[s] for s in ss) / len(ss)
        ss.sort(key=lambda s: (-base[s], s))
        for r, s in enumerate(ss):
            out[s] = m - LAM * r
    for s in base:
        if s not in out:
            out[s] = gm
    if len(out) < 20:
        return {}
    return out
