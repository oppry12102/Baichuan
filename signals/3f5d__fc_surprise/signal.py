"""业绩预告惊喜动量 v1（墟寻·觅因 3f5d）——PEAD（公告后漂移）维度，事件型连续因子。

论点：业绩预告是管理层对公司基本面的正式表态，披露前后伴随信息渐进扩散；
好消息（预增/略增/扭亏等）披露后市场对惊喜反应不足，随后数周持续向上漂移
（PEAD，post-earnings-announcement drift 的 A 股预告版）。本件对「近 40 交易日
（约一个披露季）内最近一次预告」按其业绩变动幅度中值（ADD_AMP_LOWER/UPPER 均值，
%）打分，未覆盖股 0（中性），方向=惊喜越大越看多（坏消息幅度自带负号）。

与 2ea3__forecast_dip_rebound 的分工（同数据源不同生态位）：
- 2ea3 v2 赚「坏消息超跌→反弹确认」的行为偏差钱（超额深度+最大反弹，仅坏消息事件）；
- 本件赚「惊喜反应不足→持续漂移」的钱（幅度大小，好/坏消息通吃，以好消息为主）。
- 独立性实证（2018-2026 h20 非重叠 N=106）：对 2ea3 v2 的 factor_scores 高斯秩
  多元正交后增量保留 94%（incr t 3.62→3.41）；两者截面相关≈0.05。

离线证据（fast_h5 同口径 harness，h20 非重叠 2018-2026，N=106，正交基准=库合成）：
- incr_ic=0.0773 t=3.62（去最小 20% 市值 t=3.61，非微盘幻觉）；
- raw ic≈0.004（与库合成近乎正交，增量全部来自独立信息）；
- 分半：H1(2018-22) t=+2.30 / H2(2023-26) t=+2.82（两半皆立，无 regime 断裂）；
- 逐年 7/9 正（2018 +1.61、2019 +1.79、2023 +1.68、2024 +3.24、2026 +1.37；
  2025 -0.09 微负）；
- 窗口全景 20/30/40/50/60/70 交易日 t=2.75/2.46/3.62/2.88/2.81/2.22（40 处峰，
  30-60 平台均 >2.4，非刀锋）；选 40=一个披露季长度的自然映射；
- 幅度缺失策略不敏感：latest 无幅度给 0 / 取窗口内最近有幅度者 / 类型中值补缺
  t=3.62/3.39/3.17——本件取最简单的「给 0」。
- 幅度符号核验（2018+ 10431 条）：预增 3606 正/0 负，预减 844 负/0 正……
  符号与类型全一致；ADD_AMP 自带符号，直接用。

契约与点时纪律：
- 数据：/data/share/stock-arena/factor-lab/cache/forecast/<symbol>.json
  （c183 日终 refresh_forecast.py 从 :9500 预拉，只读；沙箱禁网可用；
  环境变量 FACTOR_FORECAST_DIR 可覆盖）。
- NOTICE_DATE 严格 < asof（当日盘后披露不进当日截面）；
- 事件日顺延：以 NOTICE_DATE 落在 [asof-40 交易日, asof) 为准（与 2ea3 v2 同法；
  差异披露日=周末时本件用自然日比较，误差 ≤2 交易日，逐年结果已含此近似）；
- 只用 PREDICT_TYPE 与 ADD_AMP_*（NOTICE_DATE 元数据），不读 bar 数据，
  ctx.bars 只用于取指数交易日历做 40 交易日窗口换算；
- 未覆盖/无 bars/北交所：给 0.0 中性（不剔除，保持全截面排序）。

失效模式（如实报备）：
- 依赖「披露季有预告事件」：淡季截面覆盖 ~5-10 只（cov_med=27/200，window40），
  信号截面稀疏是事件型因子本性；对库合成的增量在覆盖稀疏期可能波动；
- 2025 年（全面注册制后预告披露规则变化）增量 ic≈0，需跟踪该 regime 是否持续；
- 幅度极大的预增（>300%）偶伴利好出尽，本件未做幅度截尾（原始幅度口径，无先验裁剪）。
"""
import bisect
import json
import os

FC_DIR = os.environ.get("FACTOR_FORECAST_DIR",
                        os.path.join(os.environ.get("STOCK_LIVE_HOME", "/data/share/stock-live"), "cache", "forecast"))
INDEX_SYM = "sh000300"
WINDOW = 40            # 交易日；≈一个业绩预告披露季（30-60 平台稳健，40 为峰）

_fc_cache = {}


def _forecasts(sym):
    rows = _fc_cache.get(sym)
    if rows is None:
        try:
            rows = json.load(open(os.path.join(FC_DIR, sym + ".json")))
            if not isinstance(rows, list):
                rows = []
        except Exception:
            rows = []
        _fc_cache[sym] = rows
    return rows


def _amp_of(f):
    lo = f.get("ADD_AMP_LOWER")
    hi = f.get("ADD_AMP_UPPER")
    try:
        if lo is not None and hi is not None:
            return (float(lo) + float(hi)) / 2.0
        if lo is not None:
            return float(lo)
        if hi is not None:
            return float(hi)
    except (TypeError, ValueError):
        return None
    return None


def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    if not asof:
        return {}
    idx = (ctx.get("bars") or {}).get(INDEX_SYM) or []
    idx = [b for b in idx if (b.get("ts") or "")[:10] <= asof]   # 点时纪律
    if len(idx) < 2:
        return {}
    idx_dates = [b["ts"][:10] for b in idx]
    if asof not in idx_dates:
        return {}
    i = idx_dates.index(asof)
    lo = max(0, i - WINDOW)
    lo_date = idx_dates[lo]          # 公告日须 > 此（严格窗口下界）

    out = {}
    for s in (ctx.get("universe") or []):
        if s.startswith("bj"):
            out[s] = 0.0
            continue
        best = None                   # (顺延后事件日, amp)
        for f in _forecasts(s):
            nd = (f.get("NOTICE_DATE") or "")[:10]
            if not nd or nd <= lo_date or nd >= asof:   # 严格 < asof
                continue
            amp = _amp_of(f)
            k = bisect.bisect_left(idx_dates, nd)       # 顺延到首个 >= nd 的交易日
            if k >= len(idx_dates):
                D = idx_dates[-1]
            else:
                D = idx_dates[k]
            if D >= asof:
                continue
            if best is None or D > best[0] or (D == best[0] and amp is not None):
                best = (D, amp)
        if best is None:
            out[s] = 0.0
            continue
        amp = best[1]
        out[s] = float(amp) if amp is not None else 0.0
    return out
