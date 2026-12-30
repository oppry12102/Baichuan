"""防御冷却复合因子（Defensive Cool Composite）：3f5d。

由三个互补的截面 z 分数等权合成（score = z_beta_asym + z_lowvol - z_vol_cool）：
1. z_beta_asym：近 90 日相对沪深300（sh000300）的「下行 beta − 上行 beta」，
   捕捉 beta 的方向结构（偏好下行弹性低、上行弹性高的防御性进攻股）；
2. z_lowvol：近 60 日日收益标准差（负向，低波动异象）；
3. z_vol_cool：log(近 60 日均量 / 近 180 日均量)（负向，偏好量能相对长期冷却的股票）。

三者在横截面上相关性低，分别刻画「与市场的非对称联动」「绝对波动水平」「资金活跃度趋势」，
等权 z 合成后夏普与截面预测纯度显著提升。纯标准库实现，严格按 ts <= asof 过滤。
"""
import math

INDEX_SYM = "sh000300"
K_BETA = 90
K_VOL = 60
V_SHORT = 60
V_LONG = 180


def _series(bl, asof, field="close"):
    pts = {}
    for b in bl or []:
        ts = (b.get("ts") or "")[:10]
        if asof and ts > asof:
            continue
        v = b.get(field)
        if v is None:
            continue
        try:
            fv = float(v)
        except (TypeError, ValueError):
            continue
        if fv > 0 and math.isfinite(fv):
            pts[ts] = fv
    return pts


def _zmap(d):
    vals = [v for v in d.values() if v is not None and math.isfinite(v)]
    n = len(vals)
    if n < 2:
        return {k: 0.0 for k in d}
    m = sum(vals) / n
    var = sum((v - m) ** 2 for v in vals) / (n - 1)
    sd = math.sqrt(var) if var > 0 else 0.0
    if sd == 0:
        return {k: 0.0 for k, v in d.items() if v is not None}
    return {k: ((v - m) / sd if v is not None else 0.0) for k, v in d.items()}


def _beta(y, x):
    n = len(y)
    if n < 3:
        return None
    my, mx = sum(y) / n, sum(x) / n
    cov = sum((a - my) * (b - mx) for a, b in zip(y, x))
    var = sum((b - mx) ** 2 for b in x)
    if var <= 0:
        return None
    return cov / var


def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    bars_map = ctx.get("bars") or {}
    if not asof or INDEX_SYM not in bars_map:
        return {}
    mkt_cl = _series(bars_map[INDEX_SYM], asof, "close")
    mkt_dates = sorted(mkt_cl.keys())
    mkt_ret = {}
    for i in range(1, len(mkt_dates)):
        d0, d1 = mkt_dates[i - 1], mkt_dates[i]
        mkt_ret[d1] = mkt_cl[d1] / mkt_cl[d0] - 1.0
    ret_dates = sorted(mkt_ret.keys())[-K_BETA:]
    if len(ret_dates) < K_BETA - 10:
        return {}
    mkt_sub = {d: mkt_ret[d] for d in ret_dates}
    up_d = [d for d in ret_dates if mkt_sub[d] > 0]
    dn_d = [d for d in ret_dates if mkt_sub[d] < 0]
    if len(up_d) < 12 or len(dn_d) < 12:
        return {}

    uni = ctx.get("universe") or list(bars_map.keys())
    ba_raw, lv_raw, vc_raw = {}, {}, {}
    for s in uni:
        if s == INDEX_SYM:
            continue
        bl = bars_map.get(s)
        cl = _series(bl, asof, "close")
        if not cl:
            continue
        ds = sorted(cl.keys())
        # 1. beta 非对称
        sret = {}
        for i in range(1, len(ds)):
            sret[ds[i]] = cl[ds[i]] / cl[ds[i - 1]] - 1.0
        uy = [sret[d] for d in up_d if d in sret]
        ux = [mkt_sub[d] for d in up_d if d in sret]
        dy = [sret[d] for d in dn_d if d in sret]
        dx = [mkt_sub[d] for d in dn_d if d in sret]
        bu = _beta(uy, ux) if len(uy) >= 12 else None
        bd = _beta(dy, dx) if len(dy) >= 12 else None
        if bu is not None and bd is not None and math.isfinite(bu) and math.isfinite(bd):
            ba_raw[s] = bd - bu
        # 2. 低波动（60 日收益 std，负向）
        last_ds = ds[-(K_VOL + 1):]
        lrets = [cl[last_ds[i]] / cl[last_ds[i - 1]] - 1.0 for i in range(1, len(last_ds))]
        if len(lrets) >= 30:
            m = sum(lrets) / len(lrets)
            var = sum((r - m) ** 2 for r in lrets) / (len(lrets) - 1)
            lv_raw[s] = -math.sqrt(var)
        # 3. 量能冷却（log(v60/v180)，负向：在合成时用 -z）
        vmap = _series(bl, asof, "volume")
        vds = sorted(vmap.keys())
        if len(vds) >= V_LONG - 10:
            vsub = [vmap[d] for d in vds[-V_LONG:]]
            v60 = sum(vsub[-V_SHORT:]) / min(len(vsub), V_SHORT)
            v180 = sum(vsub) / len(vsub)
            if v60 > 0 and v180 > 0:
                vc_raw[s] = math.log(v60 / v180)

    za, zl, zv = _zmap(ba_raw), _zmap(lv_raw), _zmap(vc_raw)
    out = {}
    for s in set(za) & set(zl) & set(zv):
        out[s] = za[s] + zl[s] - zv[s]
    return out
