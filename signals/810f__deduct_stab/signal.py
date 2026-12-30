"""扣非占比稳定性（盈利质量持续性）——墟寻·明鉴 810f。

论点：DEDUCT_RATIO（扣非归母净利/归母净利）越接近 1 且**逐季稳定**，说明公司利润
长期来自主营业务、不靠一次性损益（资产处置、政府补助、公允价值变动）填账。
单期高 DEDUCT_RATIO 可能是偶然；真正稀缺的是「长期稳定的高扣非占比」——这是盈利
质量可持续性的横截面度量。市场对「利润的会计质地持续性」定价不足。
与既有 earnings_quality（水平值）正交后仍有独立增量（残差 Rank IC 显著）：
水平高但忽高忽低（靠一次性损益抬轿的年份）在本件里被扣分。

口径（严点时）：
- 数据：ctx['fundamentals'][sym]（平台已按 NOTICE_DATE < asof 过滤，再二次过滤一次）；
- 取该股最近 k=8 期（按 REPORTDATE 升序）的 DEDUCT_RATIO（非 None）；
- score = -std(最后 k 期 DEDUCT_RATIO)（样本标准差 ddof=1；每期先截尾到 [0,2]，防单个异常巨值主导）；
- 不足 k 期（或有效值 < k-2）跳过该股（无分）；
- 纯函数无状态，不读价格、不联网。

离线证据（/data/share/stock-live/cache 复权面板 + 点时 top200 宇宙，非重叠 Rank IC）：
- h20: n=106 ic=0.039 t=2.34（h1 0.031 / h2 0.047；pos 0.61）；
- h5: n=429 ic=0.025 t=2.92；
- 中性化市值后 h20 ic=0.032 t=2.10；对 cc80__earnings_quality 残差 h20 t=2.25 / h5 t=2.82；
- 与现有信号截面相关：earnings_quality 0.56、net_margin_sq 0.47、ep_value 0.43、low_vol 0.36。
"""
from __future__ import annotations

K = 8


def _rd(r):
    return str(r.get("REPORTDATE") or "")[:10]


def _nd(r):
    return str(r.get("NOTICE_DATE") or r.get("REPORTDATE") or "")[:10]


def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    if not asof:
        return {}
    funds = ctx.get("fundamentals") or {}
    pr = ctx.get("params") or {}
    try:
        k = int(pr.get("k", K))
    except Exception:
        k = K
    if k < 3:
        k = 3
    out = {}
    for s in (ctx.get("universe") or []):
        rows = funds.get(s) or []
        pit = [r for r in rows if _nd(r) and _nd(r) < asof]
        if len(pit) < k:
            continue
        pit.sort(key=_rd)
        vals = [min(2.0, max(0.0, float(r.get("DEDUCT_RATIO")))) for r in pit if r.get("DEDUCT_RATIO") is not None]
        if len(vals) < k:
            continue
        v = vals[-k:]
        m = sum(v) / len(v)
        var = sum((x - m) ** 2 for x in v) / (len(v) - 1)
        if var <= 0:
            out[s] = 0.0   # 完全稳定=满分（0 方差）
            continue
        out[s] = -var ** 0.5
    return out
