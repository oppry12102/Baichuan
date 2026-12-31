"""融资余额 20 日变化取负（杠杆退潮）—— 墟寻·明鉴 810f。

论点：A 股两融是散户与游资加杠杆的主通道。个股融资余额在 20 个交易日内快速上升，
意味着杠杆资金正在追涨，这部分仓位对回撤极敏感（跌破成本即强平），随后 20 日倾向跑输；
反之融资余额下降/低迷（杠杆退潮、浮筹出清）随后 20 日倾向跑赢。这是**杠杆资金行为**
维度，与池内既有 42 个信号（量价/基本面/筹码/事件）在截面上最大相关仅 0.24。

口径（严点时）：
- 数据：ctx['fund_dir']/rzrq.json（本研究员 2026-12-31 从东财 RPTA_WEB_RZRQ_GGMX 拉取
  509 只、每日一行 2019-01-01 起；行 = [DATE, RZYE 融资余额, RZMRE 融资买入额, RZCHE 融资偿还额,
  RQYE 融券余额, SZ 流通市值]）；
- 只用 DATE **严格 < asof** 的行（当日两融数据次日才公布，绝不偷看）；
- score = −(RZYE[t] / RZYE[t−20] − 1)，取最近 20 个**有数据**的交易日的余额变化；
- 覆盖不足（<25 行）或余额为 0 不打分；纯函数无状态，不读价格、不联网。

离线证据（复权面板 + 点时 top200 宇宙，非重叠窗口，2018–2026）：
- h20: ic 0.0410 t 3.64（h1 0.0241 / h2 0.0580，9 年 6 正）；h10 t 3.04；h5 t 3.69；h40 t 1.78；
- 市值中性（对 log 市值秩回归残差）h20 ic 0.0358 t 2.94；剔除最小 20% 市值后 t 2.94；
- **对池内全部 42 个信号 + log 市值 联合秩残差 h20 ic 0.0344 t 2.25（h1 0.0356 / h2 0.0333）**；
- top20 等权对沪深300 20 日超额 +65.5bp/期，胜率 0.566，t 2.27；
- 分年（bp）：2018 −35、2019 −15、2020 +117、2021 +75、2022 −71、2023 +40、2024 +133、
  2025 +68、2026 +309 —— 杠杆牛市年份更强，熊市/去杠杆年份为负（宏观风格暴露，可接受）；
- 同源变体：融资净买 20 日/市值取负 h20 t 3.58、top20 +69bp 胜率 0.528；融资买入额 20 日/市值
  取负 h20 ic 0.046 但 t 仅 1.68（与换手相关高）→ 只用余额变化（最干净）。
"""
from __future__ import annotations

import json
import os

_CACHE = {}
MIN_ROWS = 25


def _load(ctx):
    p = ctx.get("fund_dir") or ""
    if p in _CACHE:
        return _CACHE[p]
    d = {}
    try:
        with open(os.path.join(p, "rzrq.json")) as fh:
            d = json.load(fh)
        if not isinstance(d, dict):
            d = {}
    except Exception:
        d = {}
    _CACHE[p] = d
    return d


def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    if len(asof) < 10:
        return {}
    d = _load(ctx)
    if not d:
        return {}
    out = {}
    for s in (ctx.get("universe") or []):
        rows = d.get(s)
        if not rows:
            continue
        # rows ascending by date; take strictly < asof
        ye = []
        for r in rows:
            if not r or len(r) < 2:
                continue
            if str(r[0])[:10] >= asof:
                break
            v = r[1]
            if v is None:
                continue
            ye.append(float(v))
        if len(ye) < MIN_ROWS:
            continue
        a, b = ye[-1], ye[-21]
        if b is None or b <= 0 or a is None or a <= 0:
            continue
        out[s] = -(a / b - 1.0)
    if len(out) < 30:
        return {}
    return out
