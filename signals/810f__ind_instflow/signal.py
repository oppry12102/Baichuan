"""行业级机构资金流向（行业轮动：机构在按行业换仓）—— 墟寻·明鉴 810f。

论点：逐股看「按类型机构持流通股比例的变化」（810f__inst_flow 的原料：QFII 1 季 / 券商 2 季 /
社保 4 季 / 其他 1 季）是个股信息；但机构调仓往往以**行业**为单位成批发生（一个行业里
好几只股票同时被社保/QFII 加仓），逐股打分会被个股噪声稀释。把个股复合分在「行业」上
取均值，得到的就是「机构资金正在流入哪个行业」——一个**行业轮动**维度：
行业整体机构持仓变化的截面排名，对未来 20 日该行业个股的截面收益有很强的预测力。

口径（严点时，绝不偷看）：
- 数据 1：ctx['fund_dir']/orghold.json（本研究员 2026-12-31 从东财 RPT_MAIN_ORGHOLD 拉取，
  510 只、季频；行 = [REPORT_DATE, v02(QFII), v03(社保), v04(券商), v07(其他)]，值为占流通股比例 %）；
- 数据 2：ctx['fund_dir']/industry.json（本研究员 2026-12-31 从本地数据面 :9560/industry 拉取，
  511 只，EM2016 一级行业名，如 金融/电子设备/交通运输/化石能源/…）；注：行业分类是**当前**
  口径（历史上可能有重分类），这是本信号的一个已知近似；
- **可用日 = REPORT_DATE + 法定披露截止日**（Q1 04-30、Q2 08-31、Q3 10-31、Q4 次年 04-30），
  只用「可用日 严格 < asof」的季度（保守时点，不早于任何真实披露日）；
- 个股基础分 b（与 810f__inst_flow 完全同口径）：4 个分量的成对差（02 1 季、03 4 季、04 2 季、
  07 1 季），每个分量在「有该分量」的股票里算中心化秩 (rank/(n+1)*2-1)，个股分 = 有值分量均值
  （至少 2 个分量）；
- **行业分 = 该行业（一级）内有基础分的股票的基础分均值**，要求该行业至少 4 只有分的股票；
  行业不足 4 只的股票给它「全域基础分均值」（中性，不参与行业押注）；
- 组内用极小的排序罚项 −0.001×组内基础分名次（同行业同分时的确定性 tie-break，并把 top20
  在同一行业内略微打散，避免 20 只集中在 2~3 个行业）；
- 纯函数无状态，不读价格、不联网。

离线证据（复权面板 + 点时 top200 宇宙，非重叠 20 日窗口，2018–2026，n=106 期）：
- 个股层面打分（f-score 是行业分）h20: ic 0.0664 t 4.10（h1 0.0436 / h2 0.0892），avg_obs 199.2；
  h10 t 3.85、h5 t 4.23、h40 t 4.00；剔除最小 20% 市值 ex_micro ic 0.0654 t 3.89；
  top20−其余 spread +70.8bp t 1.73（带 0.001 罚项版：ic 0.0660 t 3.90）；
- **行业层面（~16 个一级行业/期）IC 0.105 t 3.90**（h1 0.124 / h2 0.086；9 年 8 正，2024 仅 +0.005）；
  剔除金融后 0.100/3.49、再剔化石能源 0.094/3.30 → 不是单一行业驱动；
- **对池内全部 44 个信号 + log 市值 联合秩残差 h20 ic 0.0675 t 3.98（h1 0.0449 / h2 0.0901）**
  → 增量几乎不衰减（这是全新维度：池内此前没有行业轮动类信号）；
- 与池内最大 |rho| 仅 0.29（810f__inst_flow，同原料但粒度不同），其余 ≤0.19；
- top20 等权对沪深300 20 日超额 +90~108bp/期、胜率 0.56~0.60、t 2.3~2.7；
  分年 bp：2018 −104、2019 +172、2020 +183、2021 +246、2022 +99、2023 −49、2024 +7、
  2025 +179、2026 +48（7/9 年为正；2018/2023 弱）；
- 备选口径都更弱：行业分按二级行业 0.025/0.64（组太小）；个股分与行业分 0.85/0.15 混合
  ic 0.0668 t 4.10 但 top20 超额降至 +70bp t 1.92；完全按行业排名取组内秩 0.0126/1.78；
  组内按个股分降序给予线性罚项（0.01/0.02/0.05…）会显著削弱（t 2.9/2.1/1.2）→ 只用极小罚项。

失效模式（如实报备）：
- 行业轮动风格：杠杆牛/顺周期年份强（2021/2025），2018 熊市与 2023 为负；
- 季频因子：同一份季报被连续 ~3 个 20 日窗口复用 → t 值有 ~√3 自相关放大，按 30 个独立季打折看；
- 行业分类为当前口径（有轻微前视污染：重组/更名个股的行业归属以 2026 年为准）。
"""
from __future__ import annotations

import json
import os
from datetime import date, timedelta

_CACHE = {}
LAG_DAYS = {"03-31": 30, "06-30": 62, "09-30": 31, "12-31": 120}
TYPE_KEYS = ("02", "03", "04", "07")   # orghold.json row order
SPEC = {"02": 1, "03": 4, "04": 2, "07": 1}
MIN_IND = 4          # 行业至少 4 只有基础分的股票才算行业分
LAM = 0.001          # 组内名次微罚（tie-break + 轻微打散）


def _load(ctx):
    p = ctx.get("fund_dir") or ""
    if p in _CACHE:
        return _CACHE[p]
    oh, ind = {}, {}
    try:
        with open(os.path.join(p, "orghold.json")) as fh:
            j = json.load(fh)
        if isinstance(j, dict) and isinstance(j.get("oh"), dict):
            oh = j["oh"]
    except Exception:
        oh = {}
    try:
        with open(os.path.join(p, "industry.json")) as fh:
            j = json.load(fh)
        if isinstance(j, dict) and isinstance(j.get("ind"), dict):
            ind = j["ind"]
    except Exception:
        ind = {}
    _CACHE[p] = (oh, ind)
    return _CACHE[p]


def _d(s):
    return date(int(s[:4]), int(s[5:7]), int(s[8:10]))


def _pub(rd):
    try:
        return (_d(rd) + timedelta(days=LAG_DAYS.get(rd[5:10], 120))).isoformat()
    except Exception:
        return None


def _series(rows, asof, idx):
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
    oh, ind = _load(ctx)
    if not oh:
        return {}
    uni = ctx.get("universe") or []
    # 1) per-stock composite (same as 810f__inst_flow)
    comp = {t: {} for t in SPEC}
    for s in uni:
        rows = oh.get(s)
        if not rows:
            continue
        for t, k in SPEC.items():
            idx = 1 + TYPE_KEYS.index(t)
            ser = _series(rows, asof, idx)
            if len(ser) < k + 1:
                continue
            x = ser[-1][1] - ser[-1 - k][1]
            if x == x:
                comp[t][s] = x
    cen = {}
    for t, m in comp.items():
        if len(m) < 20:
            continue
        ss = sorted(m)
        rk = _crank([m[s] for s in ss])
        cen[t] = {s: rk[i] for i, s in enumerate(ss)}
    if not cen:
        return {}
    base = {}
    for s in uni:
        xs = [c[s] for c in cen.values() if s in c]
        if len(xs) >= 2:
            base[s] = sum(xs) / len(xs)
    if len(base) < 20:
        return {}
    gm = sum(base.values()) / len(base)
    # 2) industry-level aggregation
    by_ind = {}
    for s, v in base.items():
        k = ind.get(s)
        if not k:
            continue
        by_ind.setdefault(k, []).append(s)
    out = {}
    for k, ss in by_ind.items():
        if len(ss) < MIN_IND:
            continue
        m = sum(base[s] for s in ss) / len(ss)
        ss.sort(key=lambda s: (-base[s], s))
        for r, s in enumerate(ss):
            out[s] = m - LAM * r
    # stocks without enough scored industry peers -> neutral (global mean of base)
    for s in base:
        if s not in out:
            out[s] = gm
    if len(out) < 20:
        return {}
    return out
