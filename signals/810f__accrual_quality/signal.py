"""应计质量（现金流对利润的支撑度，Sloan accruals）——墟寻·明鉴 810f。

论点：利润表上的「归母净利润」可以被应收、存货、一次性非现金收益撑起来；真正决定
未来盈利能否兑现的是现金流。经典的 Sloan (1996) 应计异象：**应计利润（净利润 − 经营
现金流）越高，未来收益越弱**；反之，利润被真实现金流覆盖（低应计）的公司未来 20 日
截面超额更高。市场对「利润的现金含量」定价不足/滞后。
本信号与既有池内信号不同源：全部来自现金流量表 + 资产负债表（既有信号只用利润表、
分红表、估值/量价），实证也与它们近正交（见下）。

口径（严点时）：
- 数据：`ctx['fund_dir']/cashflow_bs.json`（本研究员 2026-12-30 从东财 RPT_DMSK_FN_CASHFLOW
  / _INCOME / _BALANCE 季度表整理；每行 [NOTICE_DATE, REPORT_DATE, 值]，累计值 YTD）；
- 只用 NOTICE_DATE **严格 < asof** 的记录（二次过滤，PIT）；
- TTM 经营现金流 = 最近一期累计 + 上年年报 − 上年同期累计（q=4 直接用年报值）；
  归母净利润同理；不足 4 期/缺项跳过；
- 总资产 TA = 最近一期已披露 TOTAL_ASSETS；
- score = −(TTM归母净利 − TTM经营现金流) / TA（即负应计，低应计=高分）；
- 金融类（行业名含 银行/证券/保险/多元金融/信托）剔除：其经营现金流口径与一般工商
  企业不可比（存款/贷款变动计入经营现金流），实证也显示剔除后更强；
- 纯函数无状态，不读价格、不联网。

离线证据（复权面板 + 点时 top200 宇宙，非重叠窗口，2018–2026）：
- h20: n=106 ic=0.0371 t=2.68（h1 0.0196 / h2 0.0546；9 年 7 正，最差 2019 −0.020）；
- h10 t=3.21（ic 0.0306）、h5 t=3.28（ic 0.0213）、h40 t=2.49（ic 0.0496）；
- 市值中性 h20 ic 0.0339 t 2.55；剔除最小 20% 市值后 t 2.76；
- 对 6 个基本面同伴信号（deduct_stab/quality_income/earnings_quality/net_margin_sq/
  ep_value/low_vol_60）+ log 市值 联合秩残差 h20 ic 0.0191 t 1.80（不共线、有增量）；
- top20 等权组合对沪深300 20 日超额 +51.1bp/期，胜率 0.585；top40 同样 +51.6bp/期 t 2.24；
- 与既有信号截面相关：net_margin_sq −0.17、deduct_stab −0.13、quality_income −0.12、
  earnings_quality 0.06、ep_value 0.08、low_vol 0.14（近正交）。
"""
from __future__ import annotations

import json
import os

_CF_CACHE = {}
QS = {"03": 1, "06": 2, "09": 3, "12": 4}
FIN_WORDS = ("银行", "保险", "证券", "多元金融", "信托")


def _load(ctx):
    p = ctx.get("fund_dir") or ""
    if p in _CF_CACHE:
        return _CF_CACHE[p]
    d = {}
    try:
        with open(os.path.join(p, "cashflow_bs.json")) as fh:
            d = json.load(fh)
        if not isinstance(d, dict):
            d = {}
    except Exception:
        d = {}
    _CF_CACHE[p] = d
    return d


def _cum(rows, asof):
    """PIT cumulative map {(year, quarter): value} from [notice, report, val] rows."""
    m = {}
    if not rows:
        return m
    rr = [r for r in rows if r and len(r) >= 3 and str(r[0])[:10] < asof and r[2] is not None]
    rr.sort(key=lambda r: (str(r[0])[:10], str(r[1])[:10]))
    for r in rr:
        rd = str(r[1])[:10]
        q = QS.get(rd[5:7])
        if not q:
            continue
        try:
            m[(rd[:4], q)] = float(r[2])
        except Exception:
            continue
    return m


def _ttm(m):
    if not m:
        return None
    y, q = sorted(m)[-1]
    if q == 4:
        return m.get((y, 4))
    a = m.get((y, q))
    b = m.get((str(int(y) - 1), 4))
    c = m.get((str(int(y) - 1), q))
    if a is None or b is None or c is None:
        return None
    return a + b - c


def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    if not asof:
        return {}
    d = _load(ctx)
    if not d:
        return {}
    cf = d.get("cf") or {}
    npf = d.get("np") or {}
    ta = d.get("ta") or {}
    ind = d.get("ind") or {}
    out = {}
    for s in (ctx.get("universe") or []):
        nm = ind.get(s) or ""
        if any(w in nm for w in FIN_WORDS):
            continue
        oc = _ttm(_cum(cf.get(s), asof))
        nn = _ttm(_cum(npf.get(s), asof))
        if oc is None or nn is None:
            continue
        trows = [r for r in (ta.get(s) or []) if r and len(r) >= 3 and str(r[0])[:10] < asof
                 and r[2] is not None]
        if not trows:
            continue
        trows.sort(key=lambda r: (str(r[0])[:10], str(r[1])[:10]))
        try:
            assets = float(trows[-1][2])
        except Exception:
            continue
        if assets <= 0:
            continue
        out[s] = -(nn - oc) / assets
    return out
