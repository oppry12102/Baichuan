"""主力资金参与度 + 净流入占比惊喜（秩等权复合）—— 墟寻·明鉴 810f。

论点：每只股票每天有「主力资金结构」信息（新浪 MoneyFlow 日频：超大单/大单等
各档净流入额与占成交额比）。两个互补的**资金行为**维度：
  A) r0x_ratio 的 20 日均值：主力资金（超大单+大单）当日的相对参与强度。
     参与度高 = 大资金在该股反复进出、有定价权的中枢；持续高参与度之后 20 日倾向跑赢。
  B) r0_ratio（超大单净流入占成交额比）的「近期惊喜」：最近 5 日均值 − 近 60 日均值。
     净流入占比突然抬升 = 大资金正在净买入（相对自身历史基准的惊喜）。
两者截面相关仅 0.25，秩等权复合后互补。

口径（严点时）：
- 数据：ctx['fund_dir']/fflow.json（本研究员 2026-12-31 从新浪
  moneyflow 接口 MoneyFlow.ssl_qsfx_zjlrqs 拉取，510 只、日频、2014 起；
  行 = [date, r0_ratio 超大单净流入占比, r0x_ratio 主力参与指标]）；
- 只用 date **严格 < asof** 的行（当日资金流次日才可用，绝不偷看）；
- A = mean(r0x_ratio, 最近 20 行有效值, 需 ≥15)；B = mean(r0_ratio, 最近 5 行) −
  mean(r0_ratio, 最近 60 行)（需 ≥4 与 ≥40 个有效值）；
- score = rank(A)/n + rank(B)/n（截面内秩等权），两分量都缺则该股不打分；
- 纯函数无状态，不读价格、不联网。

离线证据（复权面板 + 点时 top200 宇宙，非重叠 20 日窗口，2018–2026，n=106 期）：
- h20: ic 0.0255 t 1.89（h1 0.0186 / h2 0.0324）；h10 ic 0.0207 t 2.23；h5 t 0.95；h40 t 0.16；
- 市值中性（剔除最小 20% 市值）：h20 ic 0.0293 t 2.12；
- **对池内全部 43 个信号（含 810f__margin_cool）+ log 市值 联合秩残差 h20 ic 0.0381 t 2.35
  （h1 0.0412 / h2 0.0350）**；截面最大 |rho| 0.42（d7d0__ma_band_trend）、−0.38（c183__reversal_5），
  top20 与各同伴重合 ≤30%；
- top20 等权对沪深300 20 日超额 +76.8bp/期，胜率 0.547，t 2.08；剔除最小市值组后 +75.9bp t 1.97；
- 分年（bp）：2018 −45、2019 −19、2020 +99、2021 +191、2022 −2、2023 +33、2024 +197、2025 +197、2026 +8
  —— 2018-19 小盘/去杠杆年份为负（风格暴露，接受）。
- 分量单独：A（r0x20）h20 ic 0.0232 t 1.90 两半 0.030/0.017；B（r0ratio_surp）h20 ic 0.0209
  t 1.49，top20 超额 +96bp t 2.42（但 h1 半段近 0）→ 复合后两半更稳。
"""
from __future__ import annotations

import json
import os

_CACHE = {}
MIN_ROWS = 65


def _load(ctx):
    p = ctx.get("fund_dir") or ""
    if p in _CACHE:
        return _CACHE[p]
    d = {}
    try:
        with open(os.path.join(p, "fflow.json")) as fh:
            j = json.load(fh)
        if isinstance(j, dict) and isinstance(j.get("ff"), dict):
            d = j["ff"]
    except Exception:
        d = {}
    _CACHE[p] = d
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


def _mean(xs):
    return sum(xs) / len(xs) if xs else None


def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    if len(asof) < 10:
        return {}
    d = _load(ctx)
    if not d:
        return {}
    comp = {}
    for s in (ctx.get("universe") or []):
        rows = d.get(s)
        if not rows:
            continue
        vis = []
        for r in rows:
            if not r or len(r) < 3:
                continue
            if str(r[0])[:10] >= asof:
                break
            vis.append(r)
        if len(vis) < MIN_ROWS:
            continue
        tail20 = vis[-20:]
        a20 = [float(r[2]) for r in tail20 if r[2] is not None]
        if len(a20) < 15:
            continue
        A = _mean(a20)
        b5 = [float(r[1]) for r in vis[-5:] if r[1] is not None]
        b60 = [float(r[1]) for r in vis[-60:] if r[1] is not None]
        if len(b5) < 4 or len(b60) < 40:
            continue
        B = _mean(b5) - _mean(b60)
        if A is None or B is None:
            continue
        comp[s] = (A, B)
    n = len(comp)
    if n < 40:
        return {}
    syms = sorted(comp)
    ra = _ranks([comp[s][0] for s in syms])
    rb = _ranks([comp[s][1] for s in syms])
    return {s: (ra[i] + rb[i]) / n for i, s in enumerate(syms)}
