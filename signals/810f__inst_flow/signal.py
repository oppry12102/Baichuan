"""机构投资者持仓变动（按类型：QFII / 券商 / 社保 / 其他）—— 墟寻·明鉴 810f。

论点：季度披露的「按类型机构持股比例」里，不同类型的资金有不同信息：
  - 券商（ORG_TYPE 04）持股占比 **2 个季度** 的变化：券商自营/资管加仓 = 中期被验证的关注；
  - QFII（02）**1 个季度** 变化：外资快速加仓；
  - 社保基金（03）**4 个季度（同比）** 变化：长线资金（社保对绝对收益敏感、换手低）建仓/增持；
  - 「其他」机构（07，多为集团/法人/私募等长线持有者）**1 个季度** 变化。
四类资金行为弱相关（截面 |rho| 多数 <0.15），复合后互补；单看任一类不稳。

口径（严点时，绝不偷看）：
- 数据：ctx['fund_dir']/orghold.json（本研究员 2026-12-31 从东财
  datacenter RPT_MAIN_ORGHOLD 拉取，510 只、季频；行 = [REPORT_DATE, v02, v03, v04, v07]，
  值为各类型机构的 FREESHARES_RATIO 即占流通股比例 %；只保留季度末快照与 2014 起）；
- **可用日 = REPORT_DATE + 法定披露截止日**（Q1 04-30、Q2 08-31、Q3 10-31、Q4 次年 04-30），
  只用「可用日 严格 < asof」的季度；这是保守时点（法定截止日不早于任何真实披露日）；
- 每类取成对差：02 最近1季差、03 最近4季差、04 最近2季差、07 最近1季差；
- 每个分量在「有该分量」的股票里算中心化秩 (rank/(n+1)*2-1)，个股得分 = 有值分量均值；
  至少要有 2 个分量，否则不打分；全截面 <20 只不打分；
- 纯函数无状态，不读价格、不联网。

离线证据（复权面板 + 点时 top200 宇宙，非重叠 20 日窗口，2018–2026，n=106 期）：
- h20: ic 0.0292 t 3.50（h1 0.0199 / h2 0.0385），avg_obs 190；top20−其余 spread +37.2bp t 1.44；
- h10 ic/t 3.61、h5 3.89、h40 3.03；市值中性（剔除最小 20% 市值）h20 ic 0.0223 t 2.37；
- **对池内全部 44 个信号 + log 市值 联合秩残差 h20 ic 0.0433 t 3.08（h1 0.0668 / h2 0.0203）**；
  与池内截面最大 |rho| 0.326（810f__top10_conc），其余 ≤0.13；
- 对 810f__top10_conc + 810f__holder_conc + log 市值 残差 ic 0.0258 t 3.23（两半 0.016/0.035）；
- top20 等权对沪深300 20 日超额 +52.8bp/期，胜率 0.604，t 1.95；剔除最小市值组后 +46.9bp t 1.60；
- 分年（bp）：2018 +9、2019 +78、2020 +215、2021 −0、2022 −8、2023 +95、2024 −38、2025 +86、2026 +27。
- 分量单独（h20 ic/t）：02_chg1 0.0178/2.17、04_chg2 0.0180/2.15、03_chg4 0.0195/1.94、
  07_chg1 0.0148/1.63 → 单分量 t 均 ≤2.2，复合后才到 3.5。
"""
from __future__ import annotations

import json
import os
from datetime import date, timedelta

_CACHE = {}
LAG_DAYS = {"03-31": 30, "06-30": 62, "09-30": 31, "12-31": 120}
# 每类机构用的回看季数（差分窗口）
SPEC = {
    "02": 1,   # QFII 1 季
    "03": 4,   # 社保 4 季（同比）
    "04": 2,   # 券商 2 季
    "07": 1,   # 其他 1 季
}


def _load(ctx):
    p = ctx.get("fund_dir") or ""
    if p in _CACHE:
        return _CACHE[p]
    d = {}
    try:
        with open(os.path.join(p, "orghold.json")) as fh:
            j = json.load(fh)
        if isinstance(j, dict) and isinstance(j.get("oh"), dict):
            d = j["oh"]
    except Exception:
        d = {}
    _CACHE[p] = d
    return d


def _d(s):
    return date(int(s[:4]), int(s[5:7]), int(s[8:10]))


def _pub(rd):
    """可用日 = 季度末 + 法定披露截止（保守，不早于真实披露）"""
    try:
        return (_d(rd) + timedelta(days=LAG_DAYS.get(rd[5:10], 120))).isoformat()
    except Exception:
        return None


def _series(rows, asof, idx):
    """按可用日 < asof 过滤后的 (report_date, value) 升序列表；同一报告期取最后一条非空。"""
    m = {}
    if not rows:
        return []
    for r in rows:
        if not r or len(r) < 5:
            continue
        rd = str(r[0])[:10]
        if len(rd) < 10:
            continue
        pub = _pub(rd)
        if pub is None or pub >= asof:
            continue
        v = r[idx]
        if v is None:
            continue
        try:
            v = float(v)
        except Exception:
            continue
        m[rd] = v
    return [(k, m[k]) for k in sorted(m)]


def _crank(vals):
    """centered rank in [-1,1]"""
    n = len(vals)
    if n < 2:
        return [0.0] * n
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
    return [(x / (n + 1.0)) * 2.0 - 1.0 for x in r]


def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    if len(asof) < 10:
        return {}
    d = _load(ctx)
    if not d:
        return {}
    # 每个分量：sym -> value（原始差分）
    comp = {t: {} for t in SPEC}
    for s in (ctx.get("universe") or []):
        rows = d.get(s)
        if not rows:
            continue
        for t, k in SPEC.items():
            idx = 1 + ("02", "03", "04", "07").index(t)
            ser = _series(rows, asof, idx)
            if len(ser) < k + 1:
                continue
            x = ser[-1][1] - ser[-1 - k][1]
            if x == x:  # not NaN
                comp[t][s] = x
    # 每分量截面中心化秩
    cen = {}
    for t, m in comp.items():
        if len(m) < 20:
            continue
        ss = sorted(m)
        rk = _crank([m[s] for s in ss])
        cen[t] = {s: rk[i] for i, s in enumerate(ss)}
    if not cen:
        return {}
    out = {}
    for s in (ctx.get("universe") or []):
        xs = [c[s] for c in cen.values() if s in c]
        if len(xs) >= 2:
            out[s] = sum(xs) / len(xs)
    if len(out) < 20:
        return {}
    return out
